"""The line-based interactive session.

Each message continues one conversation and one event log. Output goes to the
terminal's own scrollback; only the input line and the status below it are
redrawn. Other features extend the session through `wippen.repl.interaction`.
"""

import json
import os
import select
import sys
from collections.abc import Callable, Iterable
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application, get_app_session, run_in_terminal
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import to_filter
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input import DummyInput, Input
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Dimension, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output, create_output
from prompt_toolkit.output.plain_text import PlainTextOutput

from ..core.attachments import MediaBlock, TextBlock
from ..core.compaction import compact_context, without_trailing_reminder
from ..core.cost import PriceCall, TaskBaseline
from ..core.context import ContextLimits, ContextMeter, ContextPolicy
from .display import STYLE, BannerInfo, ReplyTiming, TerminalDisplay
from .composer import Composer
from ..core.inbox import MAX_WAKES, Entry, InboxError, rendered, starts_task
from ..core.events import EventLog, LogUnavailable
from .interaction import (
    Approval, ApprovalChoice, ApprovalRequest, Command, CompletionSource, Suggestion, TodoItem, TodoSource,
)
from ..core.loop import ModelSession, run
from ..core.manual_compaction import plan_manual_compaction
from ..core.media_submission import UnreadyAttachmentInput, validate_user_media
from ..core.messages import (
    FINAL_TURN, Conversation, MediaRejected, Message, ModelError, ToolCall, UserMessage, content_fields, message_record,
)
from ..core.old_images import ImagePosition, old_images
from ..core.session_open import CurrentLog, open_session
from ..core.rule_items import RuleError, SessionRules
from ..core.branching import fork_session
from ..core.input_draft import InputDraft, input_draft
from ..core.file_versions import UNREAD_VERSION, earlier_file_versions
from ..core.sessions import (
    ResumeError, RestoredSession, SessionNotFound, SessionSummary, find_session, instructions_message, list_sessions,
    restore, restore_before_input,
)
from ..core.tool_registry import MandatoryApproval, ToolApproval, ToolError, ToolRegistry
from ..core.tool_batches import RepeatedFailure
from ..safety.policy import EDIT_ACTIONS
from ..tools.attachments import read_attachment, resize_new_images
from ..tools.workspace import Workspace
from .attachments import attachment_paths, clipboard_image, is_request_refusal


if TYPE_CHECKING:
    from ..core.dreaming import DreamRun
    from ..safety.managed_network import NetworkRequest, NetworkSession

# At the prompt, a second ctrl+c within this many seconds quits. The first
# press only clears the input, so a press meant to stop a turn that has just
# ended cannot quit by itself. Claude Code documents the same two presses.
QUIT_PRESS_SECONDS = 1.0
# Waiting for a dream at exit joins its worker for at most this long at a
# time, and shows the time waited this often.
DREAM_JOIN_SECONDS = 0.1
DREAM_PROGRESS_SECONDS = 5.0


@dataclass(frozen=True)
class ReplSettings:
    """What the command line has already decided for every session of this process."""

    new_session: Callable[[], ModelSession]
    log_dir: Path
    workdir: Path
    started: dict
    limits: ContextLimits
    max_turns: int | None
    token_budget: int | None
    policy: ContextPolicy
    model: str
    protocol: str
    instructions: str
    registry: ToolRegistry
    # Set by --yes: approve every side-effecting call without asking.
    approve_all: Callable[[ToolCall], ToolApproval] | None = None
    # Shared with tools that write to the session log.
    current_log: CurrentLog | None = None
    # Turns typed input into the message sent, for example by expanding @ references.
    prepare_input: Callable[[str], str | UserMessage] | None = None
    # Process-wide MCP servers emit their final events into the last open session.
    close_extensions: Callable[[], None] | None = None
    # CLI adapters reconstruct the request prefix from the original record.
    price: PriceCall | None = None
    max_cost: Decimal | None = None
    offline_shell: bool = False
    network: "NetworkSession | None" = None
    resume_session: Callable[[RestoredSession], tuple[ModelSession, ToolRegistry, dict]] | None = None
    prepare_session: Callable[[RestoredSession | None], tuple[ModelSession, ToolRegistry, dict]] | None = None
    close_session_extensions: Callable[[], None] | None = None
    rules: SessionRules | None = None
    on_session_open: Callable[["Repl"], None] | None = None
    on_start: Callable[["Repl"], None] | None = None
    startup_selection: SessionSummary | None = None

    @property
    def has_task_budget(self) -> bool:
        return self.token_budget is not None or self.max_cost is not None


class SlashCommands:
    """Completes command names while the input is a bare `/name`."""

    def __init__(self, commands: dict[str, Command]):
        """Read the live registry, so commands added later are offered too."""
        self._commands = commands

    def suggest(self, before_cursor: str) -> Iterable[Suggestion]:
        """Offer every command whose name starts with what was typed after the slash."""
        if not before_cursor.startswith("/") or any(char.isspace() for char in before_cursor):
            return ()
        typed = before_cursor[1:]
        return [
            Suggestion("/" + command.name, len(before_cursor), meta=command.summary)
            for name, command in sorted(self._commands.items())
            if name.startswith(typed)
        ]


class _Completer(Completer):
    """Asks every registered source, in order."""

    def __init__(self, sources: list[CompletionSource]):
        self._sources = sources

    def get_completions(self, document: Document, complete_event) -> Iterable[Completion]:
        before = document.text_before_cursor
        for source in self._sources:
            for suggestion in source.suggest(before):
                yield Completion(
                    suggestion.text, start_position=-suggestion.replace,
                    display=suggestion.display, display_meta=suggestion.meta,
                )


class _TaskBudgetError(InboxError):
    """The current task cannot continue, but an independent queued task can start."""


class Repl:
    """One interactive process. `/new` replaces the conversation and starts a new log."""

    def __init__(
        self, settings: ReplSettings, *,
        input: Input | None = None, output: Output | None = None, display_output: Output | None = None,
    ):
        """Use the real terminal unless a test passes its own input and outputs."""
        self.settings = settings
        self.live_input = input is None and sys.platform != "win32" and bool(sys.stdin and sys.stdin.isatty())
        self._composer: Composer | None = None
        if sys.platform == "win32":
            if output is None and sys.stdout is not None and not sys.stdout.isatty():
                # prompt_toolkit's Windows output requires a console screen buffer.
                # Prefer the console on stderr when redirected, or use plain text.
                output = (create_output(stdout=sys.stderr) if sys.stderr is not None and sys.stderr.isatty()
                          else PlainTextOutput(sys.stdout))
            if input is None:
                try:
                    input = get_app_session().input
                except FileNotFoundError:
                    # Without an attached console, opening CONIN$ fails. Treat
                    # this as EOF rather than crashing or accepting redirected input.
                    input = DummyInput()
        self._input = input
        self._output = output
        self.display = TerminalDisplay(display_output or output or create_output())
        self.commands: dict[str, Command] = {}
        self._aliases: dict[str, str] = {}
        for command in BUILTIN_COMMANDS:
            self.add_command(command)
        self.completion_sources: list[CompletionSource] = [SlashCommands(self.commands)]
        self.todos: TodoSource = lambda: ()
        self.dream_run: DreamRun | None = None
        # Apply workspace state before discovery. The returned callback still
        # reports it in the normal display order once the session is open.
        self.prepare_session_state: Callable[[RestoredSession | None], Callable[[], None]] | None = None
        self._allowed: set[tuple[str, str]] = set()
        self._pending: list[Message] = []
        self.attachment_workspace: Workspace | None = None
        self._attachments: list[MediaBlock] = []
        self._typed_command: str | None = None
        self._refused_turn: int | None = None
        # The session left by the last switch, for `/resume -`.
        self._previous_session: str | None = None
        self._completion_notices: list[str] = []
        self._task_baseline: TaskBaseline | None = None
        bindings = KeyBindings()

        @bindings.add("escape", "enter")
        @bindings.add("c-j")
        def _new_line(event) -> None:
            event.current_buffer.insert_text("\n")

        @bindings.add(Keys.BracketedPaste)
        def _paste_paths(event) -> None:
            try:
                if self._stage_paths(event.data):
                    return
            except ModelError as exc:
                run_in_terminal(lambda detail=str(exc): self.display.error(detail))
                return
            # Match prompt_toolkit's handling for normal multiline terminal paste.
            event.current_buffer.insert_text(event.data.replace("\r\n", "\n").replace("\r", "\n"))

        @bindings.add("c-v")
        def _paste_image(event) -> None:
            try:
                image = clipboard_image()
                if image is not None:
                    self.stage_attachments((image,))
                    return
            except ModelError as exc:
                run_in_terminal(lambda detail=str(exc): self.display.error(detail))
                return

        self._prompt = PromptSession(
            input=input, output=output, key_bindings=bindings, style=STYLE,
            include_default_pygments_style=False, completer=_Completer(self.completion_sources),
            complete_while_typing=True, complete_in_thread=True, reserve_space_for_menu=0,
        )
        # prompt_toolkit lets the input grow to the bottom of the terminal,
        # which pushes the status line there. Keep the status under the input,
        # and open room below it only while the completion menu is showing.
        window = self._prompt.layout.current_window
        window.dont_extend_height = to_filter(True)
        window.height = self._input_height
        self._log: EventLog | None = None
        self._session_resources = ExitStack()
        self._reconcile_error: str | None = None
        # The last explanation of skipped pending messages, shown once.
        self._waiting_hint = ""
        self._exit_status: int | None = None
        self._clock: Callable[[], float] = monotonic
        self._quit_armed_until: float | None = None

    @property
    def log(self) -> EventLog:
        """The open session's log."""
        if self._log is None:
            raise RuntimeError("No session is open.")
        return self._log

    @property
    def tool_names(self) -> frozenset[str]:
        """Names of the tools this process offers, which are also the permission actions."""
        registries = (self.settings.registry, *((self._registry,) if self._log is not None else ()))
        return frozenset(definition.name for registry in registries for definition in registry.definitions)

    def terminal(self, operation, *, modal=False):
        composer = self._composer
        if composer is not None:
            return composer.call(operation, modal=modal)
        return operation()

    def ask_questions(self, questions: list[dict]) -> list[dict]:
        from .questions import question_dialog

        return self.terminal(lambda: question_dialog(self.display, self._input, self._output, questions), modal=True)

    def add_message(self, message: Message) -> None:
        """Add a message from a command to the conversation, or before the first input."""
        if self.conversation is None:
            self._pending.append(message)
        else:
            self.conversation = self.conversation.append(message)

    def add_command(self, command: Command) -> None:
        """Register a slash command; names and aliases are unique together."""
        for name in (command.name, *command.aliases):
            if self.command(name) is not None:
                raise ValueError(f"/{name} is already registered.")
        self.commands[command.name] = command
        self._aliases.update(dict.fromkeys(command.aliases, command.name))

    def command(self, name: str) -> Command | None:
        """Find a command by its name or one of its aliases."""
        return self.commands.get(self._aliases.get(name, name))

    def run(self, resume: str | None = None) -> int:
        """Read messages until /exit, ctrl+d or a second ctrl+c, then close the log.

        `resume` is None for a new session, "latest" for the newest earlier
        session here, "pick" to choose from a list, or the start of a session ID.
        """
        self._exit_status = None
        self._quit_armed_until = None
        restored = self._restore_at_start(resume) if resume is not None else None
        try:
            self._open_session(restored)
        except LogUnavailable as exc:
            self.display.error(f"{exc} Starting a new session.")
            restored = None
            self._open_session()
        try:
            self.display.banner(self._banner(), self._columns())
            if restored is not None:
                self.display.recap(restored.session_id, restored.exchanges)
            self._session_notices()
            self._show_completions()
            if self.settings.on_start is not None:
                self.settings.on_start(self)
            while self._exit_status is None:
                # After one ctrl+c the prompt returns unchanged, so a second
                # press quits instead of stopping a request started in between.
                if self._quit_armed_until is None:
                    if self._draft is None and not self._attachments and self._withdrawn_drafts:
                        self._set_draft(self._withdrawn_drafts.pop())
                        self.display.notice("Restored the earlier rejected input for editing.")
                    if self._deliver_waiting():
                        continue
                try:
                    draft = self._draft
                    text = self._prompt.prompt(
                        self._prompt_message, bottom_toolbar=self._status, default=draft.text if draft and draft.text is not None else "",
                        placeholder=FormattedText([("class:placeholder", "Ask Wippen. / opens commands.")]),
                    )
                except KeyboardInterrupt:
                    cleared = draft is not None or bool(self._attachments or self._prompt.default_buffer.text.strip())
                    self._draft = None
                    self._attachments.clear()
                    if cleared:
                        self._pause_held_work()
                    now = self._clock()
                    if self._quit_armed_until is not None and now <= self._quit_armed_until:
                        break
                    self._quit_armed_until = now + QUIT_PRESS_SECONDS
                    self.display.hint("press ctrl+c again to quit")
                    continue
                except EOFError:
                    break
                self._quit_armed_until = None
                self._draft = None
                entry = text.strip()
                if not entry and not self._attachments:
                    continue
                try:
                    if draft is None and self._stage_paths(entry):
                        continue
                except ModelError as exc:
                    self.display.error(str(exc))
                    continue
                if entry.startswith("/"):
                    self.run_command(text)
                else:
                    self.send(text)
                if self._exit_status is not None:
                    break
            self._finish_dream()
        finally:
            try:
                if self.settings.close_extensions is not None:
                    self.settings.close_extensions()
            finally:
                self._close_session()
        return self._exit_status or 0

    def _finish_dream(self) -> None:
        """Settle a background dream before the process exits.

        Nothing waits for a run that sent no request or has written its
        records. A reply that has arrived is paid for and only local writes
        remain, so the exit waits for them without asking. While the request
        is in flight, the user chooses between waiting for it and abandoning
        it, which leaves its charge unknown.
        """
        dream = self.dream_run
        if dream is None or dream.cancel_if_idle():
            return
        if not dream.committing:
            # abandon() refuses once the reply has arrived, so an answer given
            # just as the request ended still commits the paid result.
            if self._ask_about_dream(dream) == "abandon" and dream.abandon():
                return
        self._wait_for_dream(dream)

    def _ask_about_dream(self, dream: "DreamRun") -> str:
        """Return "wait", "abandon", or "closed" if the request ended while the question was open."""
        self.display.line([("", "    "), ("class:accent", "? "), ("class:bold", "Dreaming is in progress")])
        self.display.notice("  Wait for its request to finish, or abandon it and leave its charge unknown?")
        choices = [
            ("", "      "), ("class:bold", "w"), ("", " or "), ("class:bold", "enter"), ("", " wait · "),
            ("class:bold", "a"), ("", " or "), ("class:bold", "esc"), ("", " abandon"),
        ]
        try:
            choice = self._read_key(choices, {"w": "wait", "enter": "wait", "a": "abandon"}, "abandon",
                                    stopped="Abandoning dreaming.",
                                    closed=lambda: dream.committing or not dream.worker.is_alive())
        except (KeyboardInterrupt, EOFError):
            return "abandon"
        if choice == "closed":
            self.display.notice("The dreaming request has finished.")
        return choice

    def _wait_for_dream(self, dream: "DreamRun") -> None:
        """Join the worker in short slices and show how long the wait has lasted.

        Before Python 3.14 a blocking join cannot be interrupted by ctrl+c on
        Windows, so the join is bounded. Ctrl+C abandons a request still in
        flight. Once its reply has arrived, the local commit always finishes.
        """
        if not dream.worker.is_alive():
            return
        if dream.committing:
            self.display.notice("Saving the dreaming result.")
        else:
            self.display.notice("Waiting for dreaming to finish. Press Ctrl+C to abandon it.")
        started = shown = self._clock()
        while dream.worker.is_alive():
            try:
                dream.worker.join(DREAM_JOIN_SECONDS)
                now = self._clock()
                if now - shown >= DREAM_PROGRESS_SECONDS:
                    shown = now
                    self.display.hint(f"still waiting · {now - started:.0f} s")
            except KeyboardInterrupt:
                if dream.abandon():
                    return
                self.display.notice("The reply has arrived. Saving it before exiting.")

    def _pause_held_work(self) -> None:
        """Treat ctrl+c on unsent text as a stop for the work that text was holding back.

        Otherwise clearing the editor would start the next queued task at once.
        """
        if not self.live_input or self.log.inbox.receipts.paused:
            return
        try:
            pending = self.log.inbox.pending()
        except InboxError as exc:
            self.display.error(str(exc))
            return
        task = self.log.inbox.receipts.instructions.task
        # A correction held for an earlier task never starts by itself.
        if any(row.kind != "steer" or row.target == task for row in pending):
            self.log.append("inbox.paused")
            self.display.hint("Automatic delivery paused. Use /tasks resume or send a new input.")

    def _deliver_waiting(self) -> bool:
        if not self.live_input or self.log.inbox.receipts.paused:
            return False
        # Unsent text in the editor holds back new tasks and agent messages.
        # A late correction still belongs to the task that has just answered,
        # so it goes first and the text stays in the editor.
        held = self._draft is not None or bool(self._attachments)
        try:
            limits = self.settings.limits
            limit = limits.allowed_input(limits.reserve(limits.max_output_tokens or 1024))
            byte_limit = max(0, limit - 32) * 3
            if held:
                # One correction per run, as at a free editor.
                items = self.log.inbox.select(idle=True, byte_limit=byte_limit, steers_only=True)[:1]
            else:
                items = self.log.inbox.select(idle=True, byte_limit=byte_limit)
            if not items:
                # Say why waiting messages stay put once, not at every prompt.
                reason = "" if held else self._waiting_reason()
                if reason and reason != self._waiting_hint:
                    self.display.hint(reason)
                self._waiting_hint = reason
                return False
            before = self.log.sequence
            try:
                self.send(rendered(items), entries=items)
            except _TaskBudgetError as exc:
                items = [] if held else self.log.inbox.select(idle=True, byte_limit=byte_limit, queued_only=True)
                if not items:
                    raise
                self.display.hint(str(exc))
                self.send(rendered(items), entries=items)
            return self.log.sequence > before
        except InboxError as exc:
            self.display.error(str(exc))
            return False

    def _waiting_reason(self) -> str:
        """Explain pending messages that the idle selection skipped, or return "" if there are none."""
        pending = self.log.inbox.pending()
        task = self.log.inbox.receipts.instructions.task
        held = [f"#{row.sequence}" for row in pending if row.kind == "steer" and row.target != task]
        reasons = []
        # Queued tasks and current corrections are always selected, so the rest is agent mail.
        if len(held) < len(pending):
            reasons.append(f"Agent messages wait for your next input: automatic replies stop after {MAX_WAKES} in a row.")
        if held:
            reasons.append(f"Corrections held for an earlier task: {', '.join(held)}. /tasks discard NUMBER removes one.")
        return " ".join(reasons)

    def _remaining_budget(self, baseline: TaskBaseline) -> tuple[int | None, Decimal | None]:
        """Use the existing session totals, including child settlements on resume."""
        tokens, usd = self.settings.token_budget, self.settings.max_cost
        if tokens is not None:
            if baseline.tokens is None:
                raise _TaskBudgetError("Task token usage unknown. Message kept pending. See /tasks or send a new input.")
            tokens -= self.tokens - baseline.tokens
            if tokens <= 0:
                raise _TaskBudgetError("Task token budget reached. Message kept pending. See /tasks or send a new input.")
        if usd is not None:
            cost = self.log.cost
            if cost.unpriced_calls > baseline.cost.unpriced_calls:
                raise _TaskBudgetError("Task cost unknown. Message kept pending. See /tasks or send a new input.")
            usd -= cost.known_usd - baseline.cost.known_usd
            if usd <= 0:
                raise _TaskBudgetError("Task cost limit reached. Message kept pending. See /tasks or send a new input.")
        return tokens, usd

    def send(self, typed: str, *, expanded: str | None = None, entries: list[Entry] | None = None) -> None:
        """Add a message to the conversation and run the loop until it stops.

        `expanded` replaces what was typed, for example a custom command's
        template; the log keeps both.
        """
        token_budget, max_cost = self.settings.token_budget, self.settings.max_cost
        if entries:
            # Reject before committing a receipt or spending a wake slot.
            if self._task_baseline is not None and not starts_task(entries):
                token_budget, max_cost = self._remaining_budget(self._task_baseline)
            if entries[0].kind == "steer":
                self.display.notice("The answer was already sealed. Starting the late steer as a new input.")
            else:
                self.display.notice(f"Delivering {len(entries)} queued message(s).")
        source = typed.strip() if expanded is None else expanded
        if expanded is not None and self._typed_command is not None:
            typed = self._typed_command
        # Delivered text is literal. Neither a command nor an @ reference
        # arriving in the inbox can cause a second operation at dispatch.
        prepared = typed if entries else source
        if not entries and self.settings.prepare_input is not None:
            prepared = self.settings.prepare_input(source)
        message = prepared if isinstance(prepared, UserMessage) else UserMessage(prepared)
        previous, pending = self.conversation, list(self._pending)
        # A delivered message leaves the editor's unsent text and staged
        # attachments alone. The running editor shows the text meanwhile.
        staged = () if entries else tuple(self._attachments)
        kept = (self._draft.text or "") if entries and self._draft is not None else ""
        try:
            if isinstance(message, UnreadyAttachmentInput):
                raise ModelError(message.attachment_error)
            if staged:
                blocks = message.content_blocks or (TextBlock(message.text),)
                message = UserMessage.from_blocks((*blocks, *staged))
            message, conversation = self._prepare_attachment_message(message)
        except ModelError as exc:
            self.display.error(str(exc))
            return
        text = message.text
        # The log keeps what was sent, so a resumed session sends it again.
        draft_fields = {"draft_attachment_count": len(staged)}
        before_request = self.log.inbox.receipts.instructions
        if entries:
            self.log.inbox.commit(entries, turn=self.turn + 1, new_input=True)
        else:
            self.log.append("user.message", turn=self.turn + 1, text=text, typed=typed, **draft_fields,
                            **content_fields(message, self.log.attachments))
        input_sequence = self.log.sequence
        if self._task_baseline is not None and starts_task(entries):
            self._task_baseline = TaskBaseline(self.tokens, self.log.cost)
        if not entries:
            self._attachments.clear()
        self._draft = None
        self._refused_turn = None
        self._pending = []
        self._timing = ReplyTiming()
        self.display.begin_reply()

        def execute():
            return run(
                self._model, self._log, self.settings.workdir, conversation=conversation,
                first_turn=self.turn + 1, input_sequence=input_sequence, context_limits=self.settings.limits,
                max_turns=self.settings.max_turns, token_budget=token_budget,
                on_text=lambda text: self.terminal(lambda: self.display.text(text)), context_policy=self.settings.policy,
                registry=self._registry, approve_tool=lambda call: self.terminal(lambda: self._approve_or_ask(call), modal=True),
                continue_after_failure=lambda error: self.terminal(lambda: self._continue_after_failure(error), modal=True),
                should_cancel=self._composer.cancelled.is_set if self._composer else None,
                final_turn_prompt=self._final_turn_prompt,
                context_meter=self._context_meter, context_prefix=self._context_prefix,
                max_cost=max_cost,
            )

        try:
            if self.live_input:
                composer = self._composer = Composer(self)
                composer.draft = kept
                try:
                    result = composer.run(execute)
                    if composer.cancelled.is_set() and result.stop_reason != "cancelled":
                        # An explicit stop can coincide with a budget or error result.
                        self.log.append("inbox.paused")
                finally:
                    self._composer = None
                    if composer.draft:
                        self._draft = InputDraft(composer.draft)
            else:
                result = execute()
        except KeyboardInterrupt:
            # Outside the loop's normal cancellation path, the log determines
            # which calls and billed usage already survived the interruption.
            self.turn = self._logged_turn
            self._pending = pending
            self.display.after_interrupt()
            try:
                kept_input = self._restore_interrupted_input()
            except (ResumeError, OSError) as exc:
                self.display.error(f"Closing the session because its interrupted input could not be recovered: {exc}")
                self._exit_status = 1
                return
            notice = ("stopped with ctrl+c; the tool batch was kept" if kept_input
                      else "stopped with ctrl+c; this message was not added to the conversation")
            self.display.notice("─ " + notice)
            self.display.line()
            return
        attributed = result.input_withdrawn
        # The attachment can only be withdrawn before the first attempt added
        # anything to this conversation. Later failures keep the accepted prefix.
        ambiguous = (
            bool(message.content_blocks) and result.conversation is conversation
            and result.stop_reason in {"error", "context_count_error"}
            and result.last_turn == self.turn + 1 == self._refused_turn
        )
        user_input = not entries or all(entry.user for entry in entries)
        if user_input and (attributed or (ambiguous and self._confirm_attachment_retry())):
            stop_reason = result.stop_reason if attributed else "input_refused"
            self.log.append("reply.finished", answer=None, stop_reason=stop_reason, tokens=result.tokens,
                            input_disposition="withdrawn", input_sequence=input_sequence)
            self.log.inbox.receipts.instructions = before_request
            self._pending = pending
            self.turn = result.last_turn
            self.tokens += result.tokens
            self.last_timing = self._timing
            retry = input_draft({"typed": typed, "content_blocks": message.content_blocks, **draft_fields})
            if self._draft is None and not self._attachments:
                self._set_draft(retry)
                notice = "The message was not added. Edit the draft to retry."
            else:
                self._withdrawn_drafts.append(retry)
                notice = "Your current draft is unchanged. The rejected input will return when the editor is free."
            if attributed:
                self.display.error(f"{result.input_error} {notice}")
            else:
                self.display.notice(notice)
            return
        self.conversation = result.conversation
        self.turn = result.last_turn
        self.tokens += result.tokens
        self.answer = result.answer or self.answer
        self.last_timing = self._timing
        self._log.append("reply.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
        if self.live_input and self.log.inbox.receipts.paused:
            self.display.hint("Automatic delivery paused. Use /tasks resume or send a new input.")
        recovery = ""
        if result.rejected_media is not None or self._refused_turn == result.last_turn:
            recovery = self._image_recovery_hint(result.rejected_media)
        if result.model_error:
            self.display.error(result.model_error + recovery)
        elif recovery:
            self.display.notice(recovery.strip())
        self.display.reply_end(result.stop_reason, result.tokens, self._timing)

    def _continue_after_failure(self, failure: RepeatedFailure) -> bool:
        """Ask inline, under the failed results, whether this message may go on. Stop is the default.

        Automatic refusals count too, so the question also reaches the user
        when a rule or hook keeps refusing the same call.
        """
        call, width = failure.call, max(20, self._columns() - 8)
        lines = failure.result.text.strip().splitlines()
        last = lines[0] if lines else "no message"
        if failure.refused_by is None:
            title, detail = f"The same call failed {failure.count} times in a row.", f"last error: {last}"
        else:
            title = f"The same call was refused {failure.count} times in a row."
            detail = f"refused {failure.refused_by}: {last}"
        self.display.approval(ApprovalRequest(
            call.id, call.name, f"{title} Continue this message?",
            _fit(f"{call.name} {_describe_call(call.arguments)}", width), _fit(detail, width),
        ))
        choices = [
            ("", "      "), ("class:bold", "c"), ("", " continue · "),
            ("class:bold", "s"), ("", ", "), ("class:bold", "enter"), ("", " or "), ("class:bold", "esc"), ("", " stop"),
        ]
        return self._read_key(choices, {"c": "continue", "s": "stop", "enter": "stop"}, "stop",
                              stopped="Stopping this message.") == "continue"

    def _image_recovery_hint(self, rejection: MediaRejected | None) -> str:
        """Offer handoff only when it would remove every possible rejected image."""
        window = without_trailing_reminder(self.conversation)
        candidates = [image.position for image in old_images(window)]
        if rejection is not None:
            position = ImagePosition(rejection.message_index, rejection.block_index, rejection.call_id)
            candidates = [position] if position in candidates else []
        if not candidates:
            return ""

        start_over = " Use /new to continue without the attachments."
        if self._model.compact_window is not None or self.settings.max_cost == 0 or self.settings.token_budget == 0:
            return start_over
        try:
            plan = plan_manual_compaction(window.messages)
            self._model.check_compaction_plan(window.messages, plan)
            cut = len(window.messages) - plan.keep
        except (ValueError, NotImplementedError, ModelError):
            return start_over
        # A handoff drops images in the summarized prefix. It replaces a
        # retained image only if the new window is still over budget, which
        # depends on the summary and is not what a media rejection reports.
        if any(position.message_index >= cut for position in candidates):
            return start_over
        return " Try /compact to drop the images involved, or use /new to start a fresh session."

    def _prepare_attachment_message(self, message: UserMessage) -> tuple[UserMessage, Conversation]:
        """Validate and resize the new input before writing either its log or media."""
        previous = self.conversation
        message = resize_new_images(message, previous, self._model)
        if previous is None:
            conversation = Conversation(message.text, (*self._pending, message))
        else:
            conversation = previous.append(message)
        validate_user_media(message, self._model, conversation)
        return message, conversation

    def stage_attachments(self, blocks: tuple[MediaBlock, ...]) -> None:
        """Check an explicit addition now, before queuing it for the next message."""
        attachments = (*self._attachments, *blocks)
        self._prepare_attachment_message(UserMessage.from_blocks(attachments))
        self._attachments.extend(blocks)

    def _stage_paths(self, text: str) -> bool:
        if self.attachment_workspace is None:
            return False
        paths = attachment_paths(self.attachment_workspace, text)
        if paths is None:
            return False
        self.stage_attachments(tuple(read_attachment(path) for path in paths))
        return True

    def _set_draft(self, draft: InputDraft | None) -> None:
        self._draft = draft
        self._attachments[:] = draft.attachments if draft is not None else ()
        if draft is not None and draft.text is None:
            self.display.notice("The original typed input was not recorded and cannot be restored.")
        elif draft is not None and draft.attachments_unknown:
            self.display.notice("The typed text was restored, but its images and other attachments could not be put back.")

    def _confirm_attachment_retry(self) -> bool:
        """Use a separate prompt so Enter alone never authorizes withdrawal."""
        try:
            answer = PromptSession(input=self._input, output=self._output).prompt(
                "The request with attachments was rejected. Return the input to the editor? [y/N] ",
            )
        except (KeyboardInterrupt, EOFError):
            return False
        return answer.strip().casefold() in {"y", "yes"}

    def private_archive_allowed(self) -> bool:
        check = self._registry.output_directory_allowed
        return check is not None and check(self.log.path.parent)

    def rewind_boundary(self, sequence: int) -> RestoredSession:
        """Check the chosen conversation before a combined rewind changes any files."""
        boundary = restore_before_input(self.log.path, self.settings.started, sequence, price=self.settings.price)
        self._check_chat_rules(boundary)
        return boundary

    def rewind_conversation(self, sequence: int, boundary: RestoredSession) -> None:
        """Commit the rewind and switch to the window the next resume will reconstruct."""
        self.log.append("conversation.rewound", input_sequence=sequence)
        self.log.inbox.receipts.instructions = boundary.receipts.instructions
        versions = earlier_file_versions(self.log.file_versions, boundary.file_versions)
        self.log.file_versions.clear()
        self.log.file_versions.update(versions)
        self.conversation = boundary.conversation
        self.answer = boundary.answer
        self._pending = list(boundary.pending)
        self._context_meter = boundary.context_meter
        self.context = None
        self.last_timing = None
        self._set_draft(boundary.draft)
        self.forget_tool_approvals()
        if self.prepare_session_state is not None:
            self.prepare_session_state(boundary)()
        if self.settings.rules is not None:
            self.settings.rules.reload(boundary.chat_rules)
        self._sync_session_instructions(boundary)
        self.display.notice("Conversation restored. Review the draft before sending.")

    def _restore_interrupted_input(self) -> bool:
        # A recovered tool batch closes the input without a cancelled reply.
        self.log.append("inbox.paused")
        restored = restore(self.log.path, self.settings.started, price=self.settings.price,
                           track_task_budget=self.settings.has_task_budget)
        if not restored.record_recovery(self.log):
            self.log.append("reply.finished", answer=None, stop_reason="cancelled", tokens=None)
        # An MCP call cut off here has an unknown outcome, as after a process stop.
        self.log.unknown_outcomes.update(restored.unknown_outcomes)
        kept_input = restored.conversation != self.conversation
        self.conversation = restored.conversation
        self._pending = list(restored.pending)
        self.log.inbox.receipts = restored.receipts
        self.tokens = restored.tokens
        if self._task_baseline is not None:
            self._task_baseline = restored.task_baseline
        return kept_input

    def run_command(self, text: str) -> None:
        """Run `/name args`, or say that the command does not exist."""
        name, _, args = text.strip()[1:].partition(" ")
        command = self.command(name)
        if command is None:
            self.display.error(f"Unknown command /{name}. /help lists the commands.")
            return
        self._typed_command = text
        try:
            command.run(self, args.strip())
        finally:
            self._typed_command = None

    def quit(self) -> None:
        """Leave after the current command; the log is closed as with ctrl+d."""
        self._exit_status = 0

    def resume(self, reference: str | None = None) -> None:
        """Switch to an earlier session: by ID prefix, `-` for the previous one, or chosen from a list."""
        current = self._log.session_id if self._log is not None else None
        try:
            if reference == "-":
                summary = self._previous(current)
            elif reference:
                summary = find_session(self.settings.log_dir, self.settings.started, reference, exclude=current)
            else:
                summary = self._pick("enter keeps this session", exclude=current)
                if summary is None:
                    return
            restored = self._restore(summary.path)
        except ResumeError as exc:
            self.display.error(str(exc))
            return
        self._switch_session(restored)

    def branch(self, sequence: int) -> bool:
        """Publish a validated prefix and open it as a new session."""
        if not self.private_archive_allowed():
            raise ResumeError("Branching requires a private log directory outside the workspace.")
        boundary = self.rewind_boundary(sequence)
        assert boundary.draft is not None
        # Files without a read record at the cut must be read again in the branch.
        # That includes files the source itself inherited as unread from a branch.
        unread = tuple(path for path in self.log.file_versions
                       if boundary.file_versions.get(path, UNREAD_VERSION) == UNREAD_VERSION)
        path = fork_session(self.log, sequence, boundary.draft, unread)
        return self._switch_session(self._restore(path))

    def _switch_session(self, restored: RestoredSession) -> bool:
        self._close_session()
        try:
            self._open_session(restored)
        except LogUnavailable as exc:
            self._open_session()
            self.display.error(f"{exc} Started a new session instead.")
            self._session_notices()
            return False
        self.display.recap(restored.session_id, restored.exchanges)
        self._session_notices()
        return True

    def _previous(self, current: str | None) -> SessionSummary:
        if self._previous_session is None:
            raise ResumeError("There is no previous session to return to.")
        try:
            return find_session(self.settings.log_dir, self.settings.started, self._previous_session, exclude=current)
        except SessionNotFound as exc:
            raise ResumeError(
                "The previous session cannot be resumed: it has no messages, was archived or deleted, "
                "or another process has it open."
            ) from exc

    def rename(self, name: str) -> None:
        """Label this session in the picker. Nothing is sent to the model."""
        name = " ".join(name.split())
        if not name:
            self.display.error("Give the session a name: /rename NAME")
            return
        if len(name) > 100:
            self.display.error("A session name can have at most 100 characters.")
            return
        self.log.append("session.renamed", name=name)
        self.display.notice(f"renamed · {name}")
        self.display.line()

    def _manual_compaction_budget(self) -> tuple[int, int]:
        prepared = self._model.prepare(self.conversation, allow_tools=True)
        limits = self.settings.limits
        output = limits.reserve(prepared.output_tokens) if prepared.send_at_limit else prepared.output_tokens
        before = self._context_meter.estimate(self.conversation, tuple(self._model.tools), self._context_prefix)
        return before, limits.allowed_input(output)

    def compact(self) -> None:
        """Compact the active window without spending outside the message budget."""
        if self.conversation is None or not self.conversation.messages:
            self.display.notice("There is nothing new to compact yet.")
            return
        if self.settings.max_cost == 0:
            self.display.error("The USD budget prevents compaction.")
            return
        try:
            before, allowed = self._manual_compaction_budget()
        except ModelError as exc:
            self.display.error(str(exc))
            return
        estimate = lambda window: self._context_meter.estimate(window, tuple(self._model.tools), self._context_prefix)
        replacement = compact_context(
            self._model, self.conversation, self.log, turn=self.turn, trigger="user",
            before=before, raw_input=before, estimate=estimate,
            hard_input_limit=self.settings.limits.hard_input_limit(), limits=self.settings.limits,
            allowed_input=allowed,
            allow_tools=True, budget=self.settings.token_budget,
        )
        self.tokens += replacement.tokens
        self.conversation = replacement.conversation
        if replacement.input_tokens is not None:
            self._context_meter.compacted(self.conversation, replacement.input_tokens)
            self.context = (replacement.input_tokens, self.settings.limits.window_tokens)
        if replacement.status == "unavailable":
            self.display.notice("Compacting between messages is not supported yet.")
        elif replacement.status == "token_budget":
            self.display.error("The token budget prevents compaction.")
        elif replacement.error:
            hint = " Use /new to start a fresh session." if replacement.status == "context_limit" else ""
            self.display.error(replacement.error + hint)
        self.display.line()

    def new_session(self) -> None:
        """Close the current log and start an empty conversation with a new one."""
        self._close_session()
        self._open_session()
        self.display.notice(f"new session · log {_home(self._log.path)}")
        self._session_notices()
        self.display.line()

    def _session_notices(self) -> None:
        """Show non-blocking notices once at each session opening."""
        if self._reconcile_error is not None:
            self.display.error(f"Could not queue a background result. {self._reconcile_error} "
                               "The result is saved in the log and is queued again when you resume this session.")
        # Without live input nothing is delivered automatically, so there is nothing to resume.
        if self.live_input and self.log.inbox.receipts.paused:
            self.display.hint("Automatic delivery paused. Use /tasks resume or send a new input.")
        if self.settings.rules is not None and (warning := self.settings.rules.cap_warning()) is not None:
            self.display.error(warning)
        if self.settings.on_session_open is not None:
            self.settings.on_session_open(self)

    def approve(self, request: ApprovalRequest, *, human_only=False) -> Approval:
        """Ask before a tool with side effects runs. Raises KeyboardInterrupt to stop the turn."""
        key = (request.tool, request.grant_key or request.subject)
        if not human_only and key in self._allowed:
            return Approval(ApprovalChoice.ALLOW_SESSION, remembered=True)
        self.display.approval(request)
        choice = self._choose(human_only=True) if human_only else self._choose()
        if choice == "stop":
            self.display.notice("stopped before the call")
            raise KeyboardInterrupt
        if choice == "y":
            self.display.notice("allowed once")
            return Approval(ApprovalChoice.ALLOW_ONCE)
        if choice == "s":
            self._allowed.add(key)
            self.display.notice("allowed for this session")
            return Approval(ApprovalChoice.ALLOW_SESSION)
        reason = PromptSession(input=self._input, output=self._output).prompt(
            FormattedText([("", "      reason for the model (enter to skip): ")]), style=STYLE,
            include_default_pygments_style=False,
        ).strip()
        self.display.line([("", "    "), ("class:bad", "✗ "), ("", "denied")])
        return Approval(ApprovalChoice.DENY, reason or None)

    def forget_tool_approvals(self) -> None:
        """A change to the workspace invalidates grants made under its old scope."""
        self._allowed.clear()
        if self.settings.network is not None:
            self.settings.network.forget()

    def approve_network(self, request: "NetworkRequest") -> str:
        destination = request.destination
        host = f"[{destination.host}]" if ":" in destination.host else destination.host
        self.display.approval(ApprovalRequest(
            request.call_id, request.tool, "Allow outbound HTTP(S)?",
            f"{host}:{destination.port}", f"{request.tool} · {request.directory}" + (
                " · Untrusted context requires approval for this destination in each invocation." if request.human_only else ""
            ),
        ))
        choice = self._choose(network=request.once, human_only=request.human_only)
        if choice == "stop":
            raise KeyboardInterrupt
        return {"y": "once", "s": "remember", "n": "deny"}[choice]

    def _approve_or_ask(self, call: ToolCall) -> ToolApproval:
        if isinstance(call, MandatoryApproval) or self.settings.approve_all is None:
            return self._approve_tool(call)
        return self.settings.approve_all(call)

    def _approve_tool(self, call: ToolCall) -> ToolApproval:
        """Ask about a side effect and carry the user's denial reason into the tool result."""
        title, subject, effect = _approval_text(call, offline=self.settings.offline_shell)
        # A file edit grant covers the canonical path the prompt shows, whatever
        # the later contents. For other tools the displayed subject may omit the
        # shell directory or shorten the payload, so reuse needs the same arguments.
        if call.name in EDIT_ACTIONS and isinstance(call.arguments.get("path"), str):
            grant_key = call.arguments["path"]
        else:
            grant_key = json.dumps(call.arguments, sort_keys=True, separators=(",", ":"))
        if isinstance(call, MandatoryApproval):
            request = ApprovalRequest(call.id, call.name, title, subject, f"{effect} · {call.explanation}", grant_key)
            approval = self.approve(request, human_only=True)
        else:
            approval = self.approve(ApprovalRequest(call.id, call.name, title, subject, effect, grant_key))
        if approval.choice is ApprovalChoice.DENY:
            return ToolApproval(False, "user", approval.reason)
        if approval.choice is ApprovalChoice.ALLOW_ONCE:
            return ToolApproval(True, "user", scope="once")
        return ToolApproval(True, "user", scope="remembered_session" if approval.remembered else "session")

    def _choose(self, *, network: str | None = None, human_only=False) -> str:
        """Read one key: y, s, n, or esc and ctrl+c to stop the turn.

        For a destination, `network` names what allowing it once covers.
        """
        keys = ("y", "n") if human_only else ("y", "s", "n")
        choices = [
            ("", "      "), ("class:bold", "y"), ("", f" allow for {network} · " if network else " allow once · "),
            *([] if human_only else [("class:bold", "s"),
                                     ("", " remember for this session and scope · " if network else " allow for this session · ")]),
            ("class:bold", "n"), ("", " deny · "),
            ("class:bold", "esc"), ("", " stop the turn"),
        ]
        return self._read_key(choices, dict(zip(keys, keys)), "stop", stopped="Approval stopped.",
                              height=None if network else 2)

    def _read_key(
        self, choices: list[tuple[str, str]], keys: dict[str, str], stop: str, *,
        stopped: str, height: int | None = 2, closed: Callable[[], bool] | None = None,
    ) -> str:
        """Show `choices` under the output and return the result bound to the key pressed.

        Esc and ctrl+c return `stop`. Text typed before the prompt appeared is
        discarded, so it cannot answer; if that fails, the prompt reports
        `stopped` and returns `stop`. With `closed`, the prompt also closes by
        itself once `closed()` is true and returns "closed", so it never asks
        a question that has stopped mattering.
        """
        bindings = KeyBindings()
        for key, result in keys.items():
            bindings.add(key)(lambda event, result=result: event.app.exit(result=result))
        bindings.add("escape", eager=True)(lambda event: event.app.exit(result=stop))
        bindings.add("c-c")(lambda event: event.app.exit(result=stop))
        first_render = True

        def after_render(app: Application) -> None:
            nonlocal first_render
            if first_render:
                first_render = False
                # This first render runs in raw mode, before the input reader
                # can run. Clear any bytes queued while the prompt was drawn too.
                try:
                    # Use the input the application resolved: in a real terminal
                    # `self._input` is None and prompt_toolkit opens the default one.
                    app.input.flush_keys()
                    _discard_approval_input(app.input)
                except (OSError, ValueError, NotImplementedError):
                    self.display.error(f"Could not discard pending input. {stopped}")
                    app.exit(result=stop)
                    return
            # The final render after an answer fires this too.
            if closed is not None and not app.is_done and closed():
                app.exit(result="closed")

        text = FormattedText([("class:dim", "      Text typed before this prompt was discarded.\n"), *choices])
        application = Application(
            layout=Layout(Window(FormattedTextControl(text), height=height)), key_bindings=bindings,
            style=STYLE, include_default_pygments_style=False, input=self._input, output=self._output,
            erase_when_done=True, after_render=after_render,
            # Redraw periodically only to notice that `closed()` became true.
            refresh_interval=None if closed is None else 0.1,
        )
        # prompt_toolkit 3.0.53 replays its decoded type-ahead queue after
        # pre_run but before the first render, independently of the OS queue.
        return application.run(pre_run=lambda: clear_typeahead(application.input))

    def _open_session(self, restored: RestoredSession | None = None) -> None:
        """Start a fresh model session with an empty conversation and a new log, or continue a restored one.

        A restored session appends to its own log. Raises LogUnavailable when
        another process holds that log or it changed after it was read.
        """
        finish_state = None
        fields = self.settings.started
        model = self.settings.new_session

        def prepare_registry() -> ToolRegistry:
            nonlocal finish_state, fields, model
            # Restore the roots before discovery, after the writer admits resume.
            if self.prepare_session_state is not None:
                finish_state = self.prepare_session_state(restored)
            if self.settings.prepare_session is not None:
                prepared, registry, fields = self.settings.prepare_session(restored)
            elif restored is not None and self.settings.resume_session is not None:
                prepared, registry, fields = self.settings.resume_session(restored)
            else:
                return self.settings.registry
            model = lambda: prepared
            return registry

        with ExitStack() as resources:
            current_log = self.settings.current_log
            with current_log.startup_attempt() if current_log is not None else nullcontext():
                opening = resources.enter_context(open_session(
                    self.settings.log_dir, self.settings.registry, lambda _: nullcontext(model()),
                    listeners=(self._on_event,), restored=restored, price=self.settings.price,
                    prepare_registry=prepare_registry,
                ))
                if self.settings.has_task_budget:
                    self._task_baseline = restored.task_baseline if restored else TaskBaseline()
                else:
                    self._task_baseline = None
                opening.start(fields, interactive=True)
                recovered_tokens, reconcile_error = self._reconcile(opening.log) if restored else (0, None)
            self._session_resources = resources.pop_all()
        self._log = opening.log
        self._reconcile_error = reconcile_error
        self._waiting_hint = ""
        self._allowed.clear()
        if self.settings.network is not None:
            self.settings.network.new_session()
        self._attachments.clear()
        self.conversation: Conversation | None = restored.conversation if restored else None
        self.turn = restored.last_turn if restored else 0
        self.tokens = restored.tokens + recovered_tokens if restored else 0
        self.answer = restored.answer if restored else ""
        self.last_timing: ReplyTiming | None = None
        self.context: tuple[int, int] | None = None
        self._withdrawn_drafts: list[InputDraft] = []
        self._set_draft(restored.draft if restored else None)
        self._logged_turn = self.turn
        self._timing = ReplyTiming()
        self._model = opening.model
        self._registry = opening.registry
        self.memory_temporary = bool(fields.get("memory_temporary"))
        self._final_turn_prompt = fields.get("final_turn_prompt", FINAL_TURN)
        self._context_prefix = fields.get("system", "")
        self._context_meter = restored.context_meter if restored is not None else ContextMeter()
        self._pending = list(restored.pending) if restored else []
        if restored is not None:
            self._sync_session_instructions(restored)
        if self.settings.current_log is not None:
            self.settings.current_log.attach(self._log)
        if finish_state is not None:
            finish_state()

    @staticmethod
    def _reconcile(log: EventLog) -> tuple[int, str | None]:
        """Settle background runs an earlier process left open; return their tokens and any inbox error.

        A run whose charge is linked but whose notice could not be published
        is published by the next reconcile, so the session still opens. Its
        tokens count now, as replay counts the linked record.
        """
        settled = {key for key, run in log.inbox.receipts.runs.items() if "status" in run}
        try:
            return log.agents.reconcile(), None
        except InboxError as exc:
            runs = log.inbox.receipts.runs.items()
            return sum(run["tokens"] for key, run in runs if "status" in run and key not in settled), str(exc)

    def _sync_session_instructions(self, restored: RestoredSession) -> None:
        if "workspace_instructions" in self.settings.started:
            current = self.settings.started["workspace_instructions"]
            previous = restored.workspace_instructions
            if previous is None:
                # Older logs carry the instructions as the suffix of the system prompt.
                system = restored.started.get("system", "")
                markers = ("\n\nWorkspace instructions (AGENTS.md):", "\n\nInstructions from ")
                start = min((index for marker in markers if (index := system.find(marker)) != -1), default=len(system))
                previous = system[start:]
            if current != previous:
                self.log.append("workspace.instructions_updated", instructions=current)
                self.add_message(instructions_message(current))
        if self.settings.rules is not None:
            rules = self.settings.rules.files
            if (change := rules.change_message(restored.rules)) is not None:
                self.log.append("rules.changed", **rules.change_fields(), message=change)
                self.add_message(UserMessage(change))

    def _restore_at_start(self, resume: str) -> RestoredSession | None:
        """Find and rebuild the session to continue, or explain why a new one starts."""
        try:
            # Replay validates the route and workspace. The writer still
            # rechecks visibility and the byte boundary under its lock.
            selected = self.settings.startup_selection
            if (selected is not None and selected.session_id == resume
                    and selected.path.parent == self.settings.log_dir and selected.still_selectable()):
                return self._restore(selected.path)
            if resume == "pick":
                summary = self._pick("enter starts a new session")
                if summary is None:
                    return None
            else:
                summary = find_session(self.settings.log_dir, self.settings.started, resume)
            return self._restore(summary.path)
        except ResumeError as exc:
            self.display.error(f"{exc} Starting a new session.")
            return None

    def _restore(self, path: Path) -> RestoredSession:
        """Rebuild a chosen session and check its conversation rules before the current one closes."""
        restored = restore(path, self.settings.started, price=self.settings.price,
                           track_task_budget=self.settings.has_task_budget)
        self._check_chat_rules(restored)
        return restored

    def _check_chat_rules(self, restored: RestoredSession) -> None:
        if self.settings.rules is not None:
            try:
                self.settings.rules.check(restored.chat_rules)
            except RuleError as exc:
                # A personal file may have changed since its conversation rules
                # were added, for example to reuse one of their IDs. Opening it
                # would fail only after this session closed.
                raise ResumeError(
                    f"Its conversation rules cannot be applied beside the personal rule files. {exc}",
                ) from exc

    def _pick(self, cancel: str, *, exclude: str | None = None) -> SessionSummary | None:
        """List the newest sessions in this directory and read the number of one.

        The list stops at ten sessions that can continue here. Up to ten that
        need another provider, preset or model are shown among them, dimmed and
        without a number, so they do not seem lost and cannot crowd out the rest.
        """
        rows: list[SessionSummary] = []
        for session in list_sessions(self.settings.log_dir, self.settings.started, exclude=exclude, other_routes=True):
            if sum((row.unavailable is None) == (session.unavailable is None) for row in rows) < 10:
                rows.append(session)
            if sum(row.unavailable is None for row in rows) == 10:
                break
        if not rows:
            self.display.notice("No earlier sessions in this directory.")
            return None
        sessions = [row for row in rows if row.unavailable is None]
        now = datetime.now().astimezone()
        number = 0
        for session in rows:
            start = f"{_age(session.updated, now):<10}  {_fit(session.label, 40):<40}"
            if session.unavailable is not None:
                self.display.line([("class:dim", f"     ·  {start}  · {session.unavailable}")])
                continue
            number += 1
            details = [f"{session.inputs} message" + ("" if session.inputs == 1 else "s"), session.cost.display()]
            if session.git_branch is not None:
                details.append(session.git_branch)
            if session.forked_from:
                details.append(f"branch of {session.forked_from[:8]}")
            line = [("", f"    {number:>2}  {start}"), ("class:dim", "  · " + " · ".join(details))]
            if session.interrupted:
                # The last process wrote no session.finished: it crashed or was killed.
                line += [("class:dim", " · "), ("class:accent", "interrupted")]
            self.display.line(line)
        if not sessions:
            self.display.notice("None of these can continue with the current provider and model.")
            return None
        try:
            answer = PromptSession(input=self._input, output=self._output).prompt(
                FormattedText([("", f"    number to resume ({cancel}): ")]), style=STYLE,
                include_default_pygments_style=False,
            ).strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if not answer:
            return None
        # isdigit() also accepts characters such as a superscript two, which
        # int() rejects, as it does numbers with thousands of digits.
        if not answer.isdecimal() or len(answer) > 3 or not 1 <= int(answer) <= len(sessions):
            self.display.error("No session with that number.")
            return None
        return sessions[int(answer) - 1]

    def _close_session(self) -> None:
        if self._log is None:
            return
        log, self._log = self._log, None
        self._previous_session = log.session_id
        try:
            if self.settings.close_session_extensions is not None:
                self.settings.close_session_extensions()
            # A failed recovery leaves the session totals unknown. Keep the last durable event.
            if self._exit_status != 1 and not log.write_failed:
                log.append("session.finished", answer=self.answer, stop_reason="exit", tokens=self.tokens)
        finally:
            if self.settings.current_log is not None:
                self.settings.current_log.attach(None)
            self._session_resources.close()

    def _on_event(self, name: str, data: dict) -> None:
        """Keep what the status line shows, then let the display render the event."""
        if self._task_baseline is not None and "cost" in data and name in {
            "model.finished", "context.compacted", "subagent.linked",
        }:
            self._task_baseline = self._task_baseline.after_charge(name, data)
        if name == "turn.started":
            self._logged_turn = data["turn"]
        elif name == "turn.finished":
            self._timing.add(data)
        elif name == "context.checked" and isinstance(data.get("input_tokens"), int):
            self.context = (data["input_tokens"], data["context_window_tokens"])
        if name == "security.context_marked" and self.settings.network is not None:
            # MCP servers keep running. Their open relays close, and the
            # broker decides each new connection under the marker.
            self.settings.network.close_connections()
        if is_request_refusal(name, data):
            self._refused_turn = data["turn"]
        if name == "subagent.linked" and "background_run_id" in data:
            self._completion_notices.append(f"{data['child_session_id'][:8]} {data['status']}")
        if self._completion_notices and name in {"turn.started", "reply.finished", "session.finished"}:
            self._show_completions()
        if name == "inbox.delivered":
            self.terminal(lambda: self.display.notice(f"Delivered {len(data['inbox'])} message(s) before request {data['turn']}."))
        self.terminal(lambda: self.display.event(name, data))

    def _show_completions(self):
        if self._completion_notices:
            text = ", ".join(self._completion_notices)
            self._completion_notices.clear()
            self.terminal(lambda: self.display.notice(f"Background tasks: {text}. See /tasks."))

    def _banner(self) -> BannerInfo:
        try:
            installed = version("wippen")
        except PackageNotFoundError:
            installed = None
        return BannerInfo(
            installed, self.settings.model, self.settings.protocol, _home(self.settings.workdir),
            self.settings.instructions, self._log.session_id[:8],
            self.settings.rules.totals() if self.settings.rules is not None else None,
        )

    def _input_height(self) -> Dimension:
        state = self._prompt.default_buffer.complete_state
        if state is None or not state.completions:
            return Dimension()
        return Dimension(min=1 + min(len(state.completions), 8))

    def _columns(self) -> int:
        return self._prompt.output.get_size().columns

    def _prompt_message(self) -> FormattedText:
        return FormattedText([("class:dim", "─" * self._columns() + "\n"), ("class:prompt", "› ")])

    def _status(self) -> FormattedText:
        """One line under the input: model, context, tokens, the last reply's timings, todos."""
        columns = self._columns()
        parts = [self.settings.model]
        if self._log is not None and self._log.untrusted:
            parts.append("untrusted context")
        if self.context is not None:
            used, window = self.context
            share = used * 100 // window
            parts.append(f"ctx {share}%" if share or not used else "ctx <1%")
        parts.append(f"{self.tokens:,} tok")
        if self._log is not None:
            parts.append(f"cost {self._log.cost.display()}")
        if self.last_timing is not None:
            parts.append(f"last {self.last_timing.total_ns / 1e9:.1f} s")
        todos = self.todos()
        if todos:
            done = sum(item.status == "completed" for item in todos)
            parts.append(f"todo {done}/{len(todos)}")
        if self._attachments:
            parts.insert(1, f"{len(self._attachments)} attached")
        right = "/help "
        if "settings" in self.commands:
            right = "/settings /help " if columns >= 52 else "/settings "
        left = _fit(" " + " · ".join(parts), columns - len(right) - 1)
        gap = max(1, columns - len(left) - len(right))
        fragments = [("class:dim", "─" * columns + "\n")]
        for index, part in enumerate(left.split(" · ")):
            fragments += [("class:dim", " · ")] if index else []
            fragments.append(("", part))
        return FormattedText([*fragments, ("", " " * gap), ("class:dim", right)])


def _discard_approval_input(terminal: Input) -> None:
    deadline = monotonic() + 1
    if sys.platform == "win32":
        from ctypes import WinDLL, WinError, get_last_error, wintypes
        from prompt_toolkit.input.win32 import Win32Input

        if isinstance(terminal, Win32Input):
            flush = WinDLL("kernel32", use_last_error=True).FlushConsoleInputBuffer
            flush.argtypes = (wintypes.HANDLE,)
            flush.restype = wintypes.BOOL
            if not flush(terminal.handle):
                raise WinError(get_last_error())
            return
        while terminal.read_keys():
            if monotonic() >= deadline:
                raise OSError("Could not drain the approval input")
        return

    import termios

    fd = terminal.fileno()
    if os.isatty(fd):
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        except termios.error as exc:
            raise OSError("Could not flush the approval terminal") from exc
    else:
        while select.select([fd], [], [], 0)[0]:
            if monotonic() >= deadline or not os.read(fd, 4096):
                raise OSError("Could not drain the approval input")


def _approval_text(call: ToolCall, *, offline: bool = False) -> tuple[str, str, str]:
    """Title, subject and effect of an approval, in the terms of the tool being called."""
    arguments = call.arguments if isinstance(call.arguments, dict) else {}
    if call.name == "run_command" and isinstance(arguments.get("command"), str):
        where = f" in {arguments['cwd']}" if isinstance(arguments.get("cwd"), str) else ""
        scope = "in the sandbox, with separate approval for outbound HTTP(S)" if offline else "with your account's permissions outside the sandbox"
        return "Run a shell command?", arguments["command"], f"runs{where} {scope}"
    if call.name == "edit_file" and isinstance(arguments.get("path"), str):
        old, new = (len(str(arguments.get(key, "")).splitlines()) for key in ("old_text", "new_text"))
        return "Edit a file?", arguments["path"], f"replaces {_lines(old)} with {_lines(new)}"
    if call.name == "write_file" and isinstance(arguments.get("path"), str):
        count = len(str(arguments.get("text", "")).splitlines())
        return "Write a file?", arguments["path"], f"creates or replaces the whole file with {_lines(count)}"
    return f"Allow {call.name}?", _describe_call(call.arguments), "this tool can change files or run commands"


def _lines(count: int) -> str:
    return f"{count} line" if count == 1 else f"{count} lines"


def _describe_call(arguments: object) -> str:
    """Show the call's arguments as one line of JSON."""
    return json.dumps(arguments, ensure_ascii=False, separators=(", ", ": "))


def _age(when: datetime, now: datetime) -> str:
    """How long ago, coarse enough to scan. After a week, the date."""
    seconds = (now - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 7 * 86400:
        return f"{int(seconds // 86400)} d ago"
    return f"{when:%Y-%m-%d}"


def _fit(text: str, width: int) -> str:
    """Cut a line that does not fit, keeping its start."""
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def _home(path: Path) -> str:
    """Show paths under the home directory with `~`."""
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def _help(repl: Repl, args: str) -> None:
    for name, command in sorted(repl.commands.items()):
        also = f" (also {', '.join('/' + alias for alias in command.aliases)})" if command.aliases else ""
        repl.display.line([("", f"    /{name:<12}{command.summary}{also}")])
    repl.display.hint("enter sends · esc enter or ctrl+j adds a line · ctrl+c stops a turn · "
                      "ctrl+c twice, ctrl+d or /exit quits")
    repl.display.line()


def _exit(repl: Repl, args: str) -> None:
    repl.quit()


def _resume(repl: Repl, args: str) -> None:
    repl.resume(args or None)


def _rename(repl: Repl, args: str) -> None:
    repl.rename(args)


def _new(repl: Repl, args: str) -> None:
    repl.new_session()


def _usage(repl: Repl, args: str) -> None:
    repl.display.notice(f"session    {repl.tokens:,} tokens over {repl.turn} model turns")
    repl.display.notice(f"cost       {repl._log.cost.display()}")
    for name, charge in repl._log.cost.parts:
        repl.display.notice(f"  {name:<12} {charge.display()}")
    if repl.context is not None:
        used, window = repl.context
        repl.display.notice(f"context    {used:,} of {window:,} tokens in the last request")
    if repl.last_timing is not None:
        repl.display.notice(f"last reply {repl.last_timing.describe()}")
    repl.display.notice(f"log        {_home(repl._log.path)}")
    dream = getattr(repl, "dream_run", None)
    if dream is not None and not repl.memory_temporary:
        dropped = f" · {dream.dropped} invalid candidates dropped" if dream.dropped else ""
        repl.display.notice(f"dreaming   {dream.status}{dropped} · {dream.log.cost.display()} · {_home(dream.log.path)}")
    repl.display.line()


def _compact(repl: Repl, args: str) -> None:
    repl.compact()


def _todo(repl: Repl, args: str) -> None:
    items: list[TodoItem] = list(repl.todos())
    if not items:
        repl.display.notice("No todo list yet.")
    marks = {"completed": ("class:ok", "✓"), "in_progress": ("", "›"), "pending": ("class:dim", "·")}
    for item in items:
        style, mark = marks[item.status]
        repl.display.line([("", "    "), (style, mark), ("", f" {item.text}")])
    repl.display.line()


def _tasks(repl: Repl, args: str) -> None:
    try:
        if args:
            command, _, value = args.partition(" ")
            if args == "resume" and repl._composer is None:
                if repl.log.inbox.receipts.paused:
                    repl.log.append("inbox.resumed")
                repl.display.notice("Automatic delivery resumed.")
                return
            if command == "stop":
                repl.log.agents.interrupt(value)
                repl.display.notice(f"Stop requested for child {value} and its descendants.")
                return
            if command != "discard" or not value.isdecimal() or len(value) > 18 or repl._composer is not None:
                repl.display.error("Use /tasks, /tasks stop CHILD_ID or, while idle, /tasks resume or /tasks discard SEQUENCE.")
                return
            repl.log.inbox.discard(int(value))
            repl.display.notice(f"Discarded pending message #{value}.")
        pending = repl.log.inbox.pending()
        repl.display.notice(f"Parent {repl.log.session_id}. Input revision {repl.log.inbox.receipts.revision}. "
                            f"{len(pending)} pending messages.")
        request = repl.log.inbox.receipts.instructions
        if request.corrections:
            sources = ", ".join(f"#{item.sequence}" for item in request.corrections)
            repl.display.notice(f"Corrections {sources} amend revision {request.amends}.")
        for summary in repl.log.agents.summaries():
            repl.display.notice(summary)
        for row in pending:
            held = " (earlier task, held)" if row.kind == "steer" and row.target != request.task else ""
            repl.display.notice(f"#{row.sequence} {row.kind}{held} from {row.sender} ({len(row.text.encode())} bytes)")
    except (InboxError, ToolError) as exc:
        repl.display.error(str(exc))


BUILTIN_COMMANDS = (
    Command("tasks", "show pending messages and background work", _tasks),
    Command("compact", "summarize the conversation so far to free context", _compact),
    Command("exit", "quit Wippen", _exit, aliases=("quit", "q")),
    Command("help", "list commands and keys", _help),
    Command("new", "start a new session with an empty conversation", _new),
    Command("rename", "name this session in the resume list", _rename),
    Command("resume", "continue an earlier session in this directory; - returns to the previous one", _resume),
    Command("usage", "tokens, context and the last reply's timings", _usage),
    Command("todo", "show the task list", _todo),
)
