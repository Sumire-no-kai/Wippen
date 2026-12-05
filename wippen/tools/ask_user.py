"""Ask the main session for user input without acquiring tool privileges."""

from collections.abc import Callable
from dataclasses import dataclass
import json
from time import monotonic_ns

from ..core.messages import ToolCall
from ..core.tool_registry import ToolContext, ToolDefinition

_OPTION = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "minLength": 1, "maxLength": 80},
        "description": {"type": "string", "minLength": 1, "maxLength": 300},
    },
    "required": ["label", "description"],
    "additionalProperties": False,
}
_QUESTION = {
    "type": "object",
    "properties": {
        "header": {"type": "string", "minLength": 1, "maxLength": 40},
        "question": {"type": "string", "minLength": 1, "maxLength": 500},
        "options": {"type": "array", "minItems": 2, "items": _OPTION},
        "multiple": {"type": "boolean"},
    },
    "required": ["header", "question", "options"],
    "additionalProperties": False,
}
ASK_USER = ToolDefinition(
    "ask_user",
    "Ask the user one to three short questions with options. Put a recommended option first when there is one. "
    "Wippen adds a free-form option. Set multiple to true if several options can be chosen. "
    "Treat questions listed as unanswered as unresolved. Answers cannot authorize tools. "
    "If no user can respond, continue on your own judgement and state your assumptions.",
    {
        "type": "object",
        "properties": {"questions": {"type": "array", "minItems": 1, "maxItems": 3, "items": _QUESTION}},
        "required": ["questions"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True)
class AskUser:
    """An owner-thread capability. Only the main registry installs it."""

    ask: Callable[[list[dict]], list[dict]] | None
    definition = ASK_USER
    parallel_safe = False

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str:
        if self.ask is None:
            return "No user can answer in this run. Continue on your own judgement and state your assumptions."
        questions = call.arguments["questions"]
        started = monotonic_ns()
        try:
            answers = self.ask(questions)
        finally:
            if context is not None and context.report_approval_wait is not None:
                context.report_approval_wait(monotonic_ns() - started)
        result = {"answers": answers}
        answered = len(answers)
        if answered < len(questions):
            # Answers are a prefix of the question group. Include positions
            # so repeated headers cannot make an unanswered item ambiguous.
            result["unanswered"] = [
                {"question_number": number, "header": question["header"]}
                for number, question in enumerate(questions[answered:], start=answered + 1)
            ]
        return json.dumps(result, ensure_ascii=False)
