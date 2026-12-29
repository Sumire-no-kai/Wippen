"""Run a cancellable session worker while the terminal thread owns input."""

import signal
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import copy_context
from queue import Empty, SimpleQueue
from threading import Event, Thread, current_thread, main_thread

from prompt_toolkit import PromptSession
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from ..core.inbox import Entry, InboxError, PublicationUnconfirmed
from ..core.stopping import stoppable
from .display import STYLE


def _in_reference(before_cursor: str) -> bool:
    """Whether the cursor ends an `@word`, where the idle prompt completes a path."""
    start = before_cursor.rfind("@")
    return (start >= 0 and (start == 0 or before_cursor[start - 1].isspace())
            and not any(char.isspace() for char in before_cursor[start + 1:]))


class Composer:
    """One terminal reader. Suspend it completely before opening a modal."""

    def __init__(self, repl):
        self.repl = repl
        self.cancelled = Event()
        self.owner = current_thread()
        self._requests = SimpleQueue()
        self._ended = Event()
        self._unconfirmed: Entry | None = None
        bindings = KeyBindings()

        @bindings.add("enter")
        @bindings.add("tab")
        def submit(event):
            buf = event.current_buffer
            text = buf.text.strip()
            if not text:
                return
            if text == "/tasks" or text.startswith("/tasks stop "):
                self._answer(lambda: repl.run_command(text))
            elif text.startswith("/"):
                self._answer(lambda: repl.display.hint("Use commands at the idle prompt. Ctrl+C stops this run."))
                return
            else:
                kind = "queue" if event.key_sequence[-1].key == Keys.ControlI else "steer"
                if kind == "queue" and _in_reference(buf.document.text_before_cursor):
                    # At the idle prompt this Tab would complete a path. Do not
                    # queue a fragment the user probably meant to finish.
                    self._answer(lambda: repl.display.hint(
                        "@ references are not completed or expanded while running. "
                        "Type a space first to queue the text as it is."))
                    return
                retry = self._unconfirmed
                try:
                    if retry and (retry.kind, retry.text) == (kind, text):
                        number = repl.log.inbox.enqueue(kind, text, identifier=retry.id)
                    else:
                        self._unconfirmed = None
                        number = repl.log.inbox.enqueue(kind, text)
                except InboxError as exc:
                    if isinstance(exc, PublicationUnconfirmed):
                        self._unconfirmed = exc.entry
                    self._answer(lambda: repl.display.error(str(exc)))
                    return
                self._unconfirmed = None
                when = "after this answer" if kind == "queue" else "before the next request"
                self._answer(lambda: repl.display.notice(f"#{number} queued {when}"))
            buf.reset()

        @bindings.add("escape", "enter")
        @bindings.add("c-j")
        def newline(event):
            event.current_buffer.insert_text("\n")

        @bindings.add("c-c", eager=True)
        def stop(event):
            self.cancelled.set()
            self._answer(lambda: repl.display.notice("Stopping after the current operation."))

        self.prompt = PromptSession(
            input=repl._prompt.app.input, output=repl._prompt.app.output, key_bindings=bindings,
            style=STYLE, include_default_pygments_style=False, erase_when_done=True,
        )
        self.draft = ""

    def _show(self, operation):
        """Run an operation that prints. The display clears the editor for each print."""
        try:
            return operation()
        finally:
            self.prompt.app.invalidate()

    def _answer(self, operation):
        """Show what a key press did, above the line the reply is still writing."""
        with self.repl.display.above_open_line():
            return self._show(operation)

    @contextmanager
    def _cleared(self) -> Iterator[None]:
        """Take the editor off the screen while the display prints in its place."""
        renderer = self.prompt.app.renderer
        renderer.erase()
        yield
        # The key hints stay hidden until the rows below the editor are known.
        renderer.request_absolute_cursor_position()

    def _message(self):
        """The line the reply is writing, above the input. It is printed once it is complete."""
        size = self.prompt.app.output.get_size()
        line = self.repl.display.open_line(size.columns, max(1, size.rows // 2))
        # The line keeps its own colours, not the prompt's.
        return [*((f"fg:default {style}", text) for style, text in line), ("", "  running > ")]

    def _wake(self):
        loop = self.prompt.app.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._pump)
            except RuntimeError:
                if not loop.is_closed():
                    raise
        # pre_run checks the queue again when returning from a modal.

    def call(self, operation, *, modal=False):
        if current_thread() is self.owner:
            return operation()
        future = Future()
        self._requests.put((future, operation, modal))
        self._wake()
        return future.result()

    @staticmethod
    def _complete(future, operation):
        try:
            result = operation()
        except BaseException as exc:
            # Relay the original exception (including Ctrl+C) to the owner
            # of the active run so its normal recovery path executes.
            future.set_exception(exc)
        else:
            future.set_result(result)

    def _pump(self):
        app = self.prompt.app
        if app.is_done:
            return
        while not self._requests.empty():
            future, operation, modal = self._requests.get()
            if modal:
                app.exit(result=(future, operation))
                return
            self._complete(future, lambda: self._show(operation))
        if self._ended.is_set():
            app.exit(result=None)

    def run(self, operation: Callable):
        outcome = Future()

        def work():
            with stoppable(self.cancelled.is_set):
                self._complete(outcome, operation)
            self._ended.set()
            self._wake()

        worker = Thread(target=copy_context().run, args=(work,), name="wippen-session")
        worker.start()
        try:
            while not self._ended.is_set() or not self._requests.empty():
                try:
                    with self.repl.display.above_editor(self._cleared):
                        request = self.prompt.prompt(
                            self._message, default=self.draft, pre_run=self._wake,
                            bottom_toolbar="Enter steer   Tab queue   /tasks status   Ctrl+C stop",
                        )
                except (KeyboardInterrupt, EOFError):
                    self.cancelled.set()
                    if not self._ended.is_set():
                        # The editor has closed, so say why the reply goes on for a moment.
                        self.repl.display.notice("Stopping after the current operation.")
                    break
                self.draft = self.prompt.default_buffer.text
                if request is not None:
                    future, modal = request
                    self._complete(future, modal)
                    # Keys read together with the modal's answer were kept as
                    # type-ahead. A trailing Enter would send the unsent text.
                    clear_typeahead(self.prompt.app.input)
        finally:
            # An EOF or renderer exception must not leave a worker blocked
            # waiting for an acknowledgement from a vanished terminal.
            if not self._ended.is_set():
                self.cancelled.set()
            self._drain(worker)
            # Never promote the already published submission to a fresh idle draft.
            if self._unconfirmed and self.draft.strip() == self._unconfirmed.text:
                self.draft = ""
        return outcome.result()

    def _drain(self, worker: Thread) -> None:
        """Answer the worker's remaining requests until it has ended.

        By now the stop has been requested or the run has returned. With the
        editor closed the terminal is in cooked mode, where Ctrl+C raises
        KeyboardInterrupt at any bytecode, also outside a try block. The
        caller would then recover the interrupted input from the log while
        the worker can still write to it, so ignore Ctrl+C until it returns.
        Only the main thread receives it. A Python handler, unlike SIG_IGN,
        is not inherited by processes that tools start meanwhile.
        """
        main = current_thread() is main_thread()
        pressed = Event()
        previous = signal.signal(signal.SIGINT, lambda signum, frame: pressed.set()) if main else None
        told = False
        try:
            while worker.is_alive() or not self._requests.empty():
                if pressed.is_set() and not told:
                    # Opening a connection or an unfinished tool can take a
                    # while to return. Say so rather than appear frozen.
                    self.repl.display.notice("Still stopping: waiting for the current operation to return.")
                    told = True
                try:
                    future, operation, modal = self._requests.get(timeout=0.05)
                except Empty:
                    continue
                if modal:
                    future.set_exception(KeyboardInterrupt())
                else:
                    self._complete(future, operation)
            worker.join()
        finally:
            if previous is not None:
                signal.signal(signal.SIGINT, previous)
