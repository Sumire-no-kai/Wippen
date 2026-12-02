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
    if not message.content_blocks:
        return
    if not hasattr(session, "validate_input"):
        raise ModelError("This adapter does not accept attachments yet. Remove the attachments or switch models.")
    session.validate_input(message)
    validate_window = getattr(session, "validate_media_window", None)
    if validate_window is not None:
        validate_window(conversation)


def omit_unhandled_tool_media(result: ToolResult) -> ToolResult:
    """A text-only adapter must never silently discard tool media or commit unsent bytes."""
    for index in reversed(range(len(result.content_blocks))):
        if isinstance(result.content_blocks[index], (ImageBlock, PdfBlock)):
            result = replace_tool_media(result, index)
            if not result.content_blocks:
                break
    return result


def recover_rejected_media(
    error: MediaRejected, conversation: Conversation, log: EventLog, turn: int, *,
    submitted_user: UserMessage | None, new_results: dict[str, int],
) -> tuple[str, Conversation]:
    """Change only a definitive rejection of the new tail, before any model output."""
    index = error.block_index
    if (not conversation.messages or error.message_index != len(conversation.messages) - 1
            or type(index) is not int or index < 0):
        return "error", conversation
    tail = conversation.messages[-1]
    if error.call_id is None:
        if (isinstance(tail, UserMessage) and tail is submitted_user and index < len(tail.content_blocks)
                and isinstance(tail.content_blocks[index], (ImageBlock, PdfBlock))):
            return "input_refused", conversation
        return "error", conversation
    if not isinstance(tail, ToolMessage) or error.call_id not in new_results:
        return "error", conversation
    for position, result in enumerate(tail.results):
        if result.call_id == error.call_id and index < len(result.content_blocks):
            if not isinstance(result.content_blocks[index], (ImageBlock, PdfBlock)):
                break
            replacement = replace_tool_media(result, index)
            log.append("tool.result_replaced", turn=turn, tool_sequence=new_results[result.call_id],
                       result=result_record(replacement, log.attachments))
            updated = (*tail.results[:position], replacement, *tail.results[position + 1:])
            return "retry_tool_media", replace(conversation, messages=(
                *conversation.messages[:-1], replace(tail, results=updated),
            ))
    return "error", conversation
