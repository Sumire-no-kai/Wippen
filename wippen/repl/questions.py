"""Render questions beside the conversation without accepting a chat message."""

from collections.abc import Callable

from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings

from .display import STYLE


def _line(value: str) -> str:
    """A model-supplied label or description cannot add terminal controls."""
    return "".join(char if char.isprintable() else " " for char in value)


def ask_questions(display, prompt: Callable[[str], str], questions: list[dict]) -> list[dict]:
    """Collect submitted answers in order, including when the user finishes early."""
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
                value = prompt(f"      {hint} (Esc to finish early): ").strip()
                if multiple and not value and (selected or own):
                    break
                if not value.isascii() or not value.isdecimal() or len(value) > len(str(free)):
                    display.error("Choose a number from the list.")
                    continue
                index = int(value)
                if index == free:
                    own = prompt("      Your answer (Esc to finish early): ").strip()
                    if own and not multiple:
                        break
                elif 1 <= index < free:
                    if not multiple:
                        selected = {index}
                        break
                    selected.symmetric_difference_update({index})
                else:
                    display.error("Choose a number from the list.")
            except (EOFError, KeyboardInterrupt):
                # Only completed questions have reached the answer list.
                display.notice(f"Kept {len(answers)} of {len(questions)} answers.")
                return answers
        answer = {"header": question["header"], "choices": [options[index - 1]["label"] for index in sorted(selected)]}
        if own:
            answer["text"] = own
        answers.append(answer)
    return answers


def question_dialog(display, input, output, questions: list[dict]) -> list[dict]:
    """Use the current terminal and finish early on Escape or Ctrl+C."""
    bindings = KeyBindings()

    @bindings.add("escape", eager=True)
    @bindings.add("c-c")
    def dismiss(event):
        event.app.exit(exception=KeyboardInterrupt())

    prompt = PromptSession(input=input, output=output, key_bindings=bindings, style=STYLE,
                           include_default_pygments_style=False)
    return ask_questions(display, prompt.prompt, questions)
