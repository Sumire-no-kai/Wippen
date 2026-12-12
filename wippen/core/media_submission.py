"""Intake and first-submission recovery for the approved attachment format."""

from dataclasses import dataclass, replace

from .attachments import ImageBlock, PdfBlock
from .events import EventLog
from .messages import (
    Conversation, MediaRejected, ModelError, ToolMessage, ToolResult, UserMessage, replace_tool_media, result_record,
)


@dataclass(frozen=True)
class UnreadyAttachmentInput(UserMessage):
    """An intake error to report at the same boundary as capability failures."""

    attachment_error: str = ""


def validate_user_media(message: UserMessage, session, conversation: Conversation) -> None:
    """Validate input before creating a log record or attachment blob."""
    if isinstance(message, UnreadyAttachmentInput):
        raise ModelError(message.attachment_error)
    if message.content_blocks:
        session.validate_input(message)
    session.validate_media_window(conversation)


def omit_unhandled_tool_media(result: ToolResult) -> ToolResult:
    """A text-only adapter must never silently discard tool media or commit unsent bytes."""
    for index in reversed(range(len(result.content_blocks))):
        if isinstance(result.content_blocks[index], (ImageBlock, PdfBlock)):
            result = replace_tool_media(result, index)
            if not result.content_blocks:
                break
    return result


def pending_tool_batch(
    conversation: Conversation, delivery: UserMessage | None,
) -> tuple[int, ToolMessage] | None:
    """Only the current inbox delivery may follow the unaccepted results."""
    messages = conversation.messages
    index = len(messages) - 1
    if index >= 0 and messages[index] == delivery:
        index -= 1
    if index >= 0 and isinstance(batch := messages[index], ToolMessage):
        return index, batch
    return None


def replace_batch_result(
    conversation: Conversation, target: tuple[int, ToolMessage], replacement: ToolResult,
) -> Conversation:
    index, batch = target
    messages = conversation.messages
    results = tuple(replacement if item.call_id == replacement.call_id else item for item in batch.results)
    return replace(conversation, messages=(*messages[:index], replace(batch, results=results), *messages[index + 1:]))


def recover_rejected_media(
    error: MediaRejected, conversation: Conversation, log: EventLog, turn: int, *,
    submitted_user: UserMessage | None, new_results: dict[str, int], delivery: UserMessage | None,
) -> tuple[str, Conversation]:
    """Change only a definitive rejection of the new tail, before any model output."""
    index = error.block_index
    if (not conversation.messages or type(error.message_index) is not int
            or type(index) is not int or index < 0):
        return "error", conversation
    tail = conversation.messages[-1]
    if error.call_id is None:
        if (error.message_index == len(conversation.messages) - 1 and isinstance(tail, UserMessage)
                and tail is submitted_user and index < len(tail.content_blocks)
                and isinstance(tail.content_blocks[index], (ImageBlock, PdfBlock))):
            return "input_refused", conversation
        return "error", conversation
    pending = pending_tool_batch(conversation, delivery)
    if pending is None or error.message_index != pending[0] or error.call_id not in new_results:
        return "error", conversation
    _, batch = pending
    for result in batch.results:
        if result.call_id == error.call_id and index < len(result.content_blocks):
            if not isinstance(result.content_blocks[index], (ImageBlock, PdfBlock)):
                break
            replacement = replace_tool_media(result, index)
            log.append("tool.result_replaced", turn=turn, tool_sequence=new_results[result.call_id],
                       result=result_record(replacement, log.attachments))
            return "retry_tool_media", replace_batch_result(conversation, pending, replacement)
    return "error", conversation
