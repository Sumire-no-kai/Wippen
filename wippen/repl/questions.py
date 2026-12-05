"""Render questions beside the conversation without accepting a chat message."""

from collections.abc import Callable

from prompt_toolkit import Application, PromptSession
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings

from ..tools.ask_user import QuestionsStopped
from .display import STYLE
from .session import _discard_approval_input


def _line(value: str) -> str:
    """A model-supplied label or description cannot add terminal controls."""
    return "".join(char if char.isprintable() else " " for char in value)


def ask_questions(display, prompt: Callable[[str], str], questions: list[dict]) -> list[dict]:
    """Collect submitted answers in order.

    Esc, Ctrl+C or the end of input stops the turn. `QuestionsStopped`
    carries the answers submitted before that.
    """
    answers = []
    for question in questions:
        options = question["options"]
        free = len(options) + 1
        selected = set()
        own = ""
        multiple = question.get("multiple", False)
        display.notice(f"{_line(question['header'])} · {_line(question['question'])}")
        for index, option in enumerate(options, 1):
            display.notice(f"{index}. {_line(option['label'])} · {_line(option['description'])}")
        display.notice(f"{free}. Type your own answer")
        while True:
            hint = "Number to toggle, Enter to submit" if multiple else "Select a number"
            if multiple and (selected or own):
                choices = ", ".join(str(index) for index in sorted(selected))
                summary = ", ".join(part for part in (choices, "own answer" if own else "") if part)
                hint += f" · selected {summary}"
            try:
                value = prompt(f"      {hint} (Esc to stop the turn): ").strip()
                if multiple and not value and (selected or own):
                    break
                if not value.isascii() or not value.isdecimal() or len(value) > len(str(free)):
                    display.error("Choose a number from the list.")
                    continue
                index = int(value)
                if index == free:
                    own = prompt("      Your answer (Esc to stop the turn): ").strip()
                    if own and not multiple:
                        break
                elif 1 <= index < free:
                    if not multiple:
                        selected = {index}
                        break
                    selected.symmetric_difference_update({index})
                else:
                    display.error("Choose a number from the list.")
            except (EOFError, KeyboardInterrupt) as exc:
                # Only completed questions have reached the answer list.
                display.notice(f"stopped the turn · kept {len(answers)} of {len(questions)} answers")
                raise QuestionsStopped(answers) from exc
        answer = {"header": question["header"], "choices": [options[index - 1]["label"] for index in sorted(selected)]}
        if own:
            answer["text"] = own
        answers.append(answer)
    return answers


def question_dialog(display, input, output, questions: list[dict]) -> list[dict]:
    """Use the current terminal. Esc and Ctrl+C stop the turn, as at an approval prompt."""
    bindings = KeyBindings()

    @bindings.add("escape", eager=True)
    @bindings.add("c-c")
    def stop(event):
        event.app.exit(exception=KeyboardInterrupt())

    session = PromptSession(input=input, output=output, key_bindings=bindings, style=STYLE,
                            include_default_pygments_style=False)
    first_render = True

    def discard_pending(app: Application) -> None:
        # Text typed while the model was working must not answer a question.
        # Discard it as the approval prompt does (`Repl._choose`), once: later
        # input in this dialog was typed after the questions appeared.
        nonlocal first_render
        if not first_render:
            return
        first_render = False
        try:
            app.input.flush_keys()
            _discard_approval_input(app.input)
        except (OSError, ValueError, NotImplementedError):
            display.error("Could not discard pending input. Questions stopped.")
            app.exit(exception=KeyboardInterrupt())

    session.app.after_render += discard_pending

    def prompt(message: str) -> str:
        if not first_render:
            return session.prompt(message)
        display.hint("Text typed before this prompt was discarded.")
        # prompt_toolkit replays its decoded type-ahead queue after pre_run
        # but before the first render, independently of the OS queue.
        return session.prompt(message, pre_run=lambda: clear_typeahead(session.app.input))

    return ask_questions(display, prompt, questions)
