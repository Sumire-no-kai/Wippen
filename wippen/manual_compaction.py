"""What `/compact` keeps after the summary: the author's decision and its limits.

`/compact` runs between two user inputs, so the window usually ends with the
model's final answer, not with a tool batch, and the user's current request is
often a later input rather than the first one. The author decides which recent
messages stay verbatim after the summary and what to tell the model next.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from .messages import AssistantMessage, Message, ToolMessage, UserMessage


@dataclass(frozen=True)
class ManualCompaction:
    """The decision for one `/compact`.

    `keep` is how many of the window's last messages follow the summary
    unchanged. Anthropic sends them right after the signed summary. OpenAI's
    compaction endpoint chooses what it retains itself, so there the whole
    window is summarized and `keep` has no effect.

    `reminder` is text added after the kept messages and before the next
    input, or None to add nothing.
    """

    keep: int
    reminder: str | None


def plan_manual_compaction(messages: Sequence[Message]) -> ManualCompaction:
    """Choose what `/compact` keeps verbatim and what it tells the model afterwards.

    `messages` is the current window, oldest first. A summary from an earlier
    compaction is not in it: that summary is the conversation's checkpoint,
    and a user message of kind `compaction_resume` is the reminder the earlier
    compaction added. The window ends with the model's final answer, or with
    a tool batch when the last turn stopped there.

    The plan must pass `check_plan`: leave at least one message to summarize,
    and keep each tool call on the same side of the cut as its results.
    """
    if not messages:
        raise ValueError("Cannot compact an empty message window.")
    keep = 0
    last = messages[-1]
    if isinstance(last, AssistantMessage) and not last.calls:
        if len(messages) > 2:
            previous = messages[-2]
            if isinstance(previous, UserMessage) and previous.kind == "input":
                keep = 2
            elif not (isinstance(previous, AssistantMessage) and previous.calls):
                keep = 1
    elif isinstance(last, ToolMessage):
        if (
            len(messages) > 2
            and isinstance(messages[-2], AssistantMessage)
            and messages[-2].calls
        ):
            keep = 2

    user_inputs = [
        message.text.strip()
        for message in messages
        if isinstance(message, UserMessage) and message.kind == "input" and message.text.strip()
    ]
    if len(user_inputs) >= 2:
        reminder = (
            "Continue the conversation from the summary above. "
            "Prioritize the latest user request while keeping earlier constraints that still apply.\n\n"
            f"Original request:\n{user_inputs[0]}\n\n"
            f"Latest user request:\n{user_inputs[-1]}"
        )
    elif len(user_inputs) == 1:
        reminder = (
            "Continue the conversation from the summary above. "
            "Keep the requirements from the user request below.\n\n"
            f"User request:\n{user_inputs[0]}"
        )
    else:
        reminder = None

    return ManualCompaction(keep, reminder)


def check_plan(messages: Sequence[Message], plan: ManualCompaction) -> None:
    """Reject a plan the protocols would refuse, before any request is sent.

    Anthropic's on-demand compaction (checked 2026-12-01) requires the cut to
    leave no tool call without its result on the same side, and the kept turns
    to follow the summarized ones directly.
    """
    if type(plan.keep) is not int or not 0 <= plan.keep < len(messages):
        raise ValueError(f"keep must be between 0 and {len(messages) - 1}, so something is summarized.")
    cut = len(messages) - plan.keep
    if plan.keep and isinstance(messages[cut], ToolMessage):
        raise ValueError("The kept messages cannot start with tool results; keep the call with them.")
    last = messages[cut - 1]
    if isinstance(last, AssistantMessage) and last.calls:
        raise ValueError("The summarized messages cannot end with tool calls whose results are kept.")
    if plan.reminder is not None and (not isinstance(plan.reminder, str) or not plan.reminder.strip()):
        raise ValueError("The reminder must be text, or None for no reminder.")
