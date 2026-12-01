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


# A request quoted in the reminder is cut to its first line and at most this
# many characters. A user message holds the text that was sent, so an `@`
# reference has already been expanded into the whole file; quoting it in full
# would put back the content that compaction is meant to remove.
EXCERPT_CHARACTERS = 300


def plan_manual_compaction(messages: Sequence[Message]) -> ManualCompaction:
    """Choose what `/compact` keeps verbatim and what it tells the model afterwards.

    `messages` is the current window, oldest first. A summary from an earlier
    compaction is not in it: that summary is the conversation's checkpoint,
    and a user message of kind `compaction_resume` is the reminder the earlier
    compaction added. The window ends with the model's final answer, or with
    a tool batch when the last turn stopped there.

    The plan must pass `check_plan`: leave at least one message to summarize,
    and keep each tool call on the same side of the cut as its results.

    What is kept (`keep`), by how the window ends:

    - The model's final answer right after a user input, as in
      `[..., UserMessage("Fix the bug"), AssistantMessage("Done.")]`: keep that
      last exchange, `keep=2`. The newest request and its answer are what the
      next input most likely builds on, and keeping them verbatim avoids
      depending on how well the summary paraphrased them.
    - The final answer after tool results or after a note (the last-turn note,
      or a reminder from an earlier compaction): keep only the answer,
      `keep=1`. Keeping more would mean keeping the tool call together with
      its results, which grows the window again.
    - A tool batch, `[..., AssistantMessage(calls), ToolMessage(results)]`, when
      a reply stopped before its answer (turn limit or budget): keep the call
      and its results, `keep=2`, as the automatic compaction after a tool
      batch does, so the unfinished step stays readable.
    - Anything else, or a window of two messages or fewer: keep nothing and
      summarize the whole window. With two messages, keeping both would leave
      nothing to summarize, which `check_plan` rejects.

    What the reminder says. It is added after the kept messages, so it is the
    last thing before the next user input. On Anthropic it is merged with that
    input into one user turn. It therefore must not restate a request the
    kept messages already show, or the model may answer that request again
    instead of the new one. It says:

    - that the conversation continues from the summary, and that earlier
      constraints still apply unless a later request changed them;
    - the earliest user request among the summarized messages, as a short
      excerpt, when it differs from the latest one. It is called "earliest in
      the summarized part", not "original", because after an earlier
      compaction the true first request is already inside the previous
      summary;
    - the latest request, as an excerpt, only if it was summarized rather than
      kept, together with whether it was answered or left unfinished. When
      the latest exchange is kept, only that it is already answered;
    - when the last request is answered, to reply to the message that
      follows. When it is unfinished, nothing more: the next input decides
      whether to continue it.

    A window without any user input, for example one that holds only kept
    messages and a reminder from an earlier compaction, gets no reminder: the
    summary and the messages themselves are all the model needs.
    """
    if not messages:
        raise ValueError("Cannot compact an empty message window.")

    last = messages[-1]
    finished = isinstance(last, AssistantMessage) and not last.calls
    keep = 0
    if finished and len(messages) > 2:
        previous = messages[-2]
        if isinstance(previous, UserMessage) and previous.kind == "input":
            # The latest request and its answer.
            keep = 2
        elif not (isinstance(previous, AssistantMessage) and previous.calls):
            # The answer only. A call cannot be the message before a final
            # answer, because every call is followed by its results; the
            # check stays as a guard so a call is never split from them.
            keep = 1
    elif isinstance(last, ToolMessage) and len(messages) > 2:
        previous = messages[-2]
        if isinstance(previous, AssistantMessage) and previous.calls:
            # The unfinished step: the calls and their results, together.
            keep = 2

    cut = len(messages) - keep
    summarized_requests = [_excerpt(message.text) for message in messages[:cut] if _is_request(message)]
    latest_is_kept = any(_is_request(message) for message in messages[cut:])
    if not summarized_requests and not latest_is_kept:
        return ManualCompaction(keep, None)

    parts = [
        "Continue the conversation from the summary above. Constraints from earlier requests "
        "still apply unless a later request changed them."
    ]
    if latest_is_kept:
        if summarized_requests:
            parts.append(f"Earliest request in the summarized part:\n{summarized_requests[0]}")
        # The kept messages show the latest request and its answer; repeating
        # the request here would read as asking it again.
        parts.append("The latest request and its answer follow the summary unchanged; it is already answered.")
    else:
        if len(summarized_requests) > 1:
            parts.append(f"Earliest request in the summarized part:\n{summarized_requests[0]}")
        state = "already answered" if finished else "not finished when the conversation was compacted"
        parts.append(f"Latest request ({state}):\n{summarized_requests[-1]}")
    if finished:
        # Nothing is pending, so the model's next job is the new input.
        parts.append("Reply to the message that follows this note.")
    return ManualCompaction(keep, "\n\n".join(parts))


def _is_request(message: Message) -> bool:
    """A user input with text. Notes the harness adds have their own kinds and are not requests."""
    return isinstance(message, UserMessage) and message.kind == "input" and bool(message.text.strip())


def _excerpt(text: str) -> str:
    """The first line of a request, cut to `EXCERPT_CHARACTERS`, marked when anything was left out."""
    lines = text.strip().splitlines()
    first = lines[0]
    if len(first) > EXCERPT_CHARACTERS:
        return first[:EXCERPT_CHARACTERS].rstrip() + " …"
    return first + (" …" if len(lines) > 1 else "")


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
