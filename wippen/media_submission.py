"""Intake and first-submission recovery for the approved attachment format."""

import subprocess
from collections.abc import Callable
from dataclasses import replace

from .attachments import ImageBlock, PdfBlock, TextBlock
from .events import EventLog
from .media import PdfExtractionRequired, replace_tool_media
from .messages import Conversation, MediaRejected, ModelError, ToolMessage, ToolResult, UserMessage, result_record


def prepare_user_media(
    message: UserMessage, session, consent: Callable[[], bool] | None = None,
) -> UserMessage:
    """Check before writing any blob. Local PDF extraction must be explicitly chosen."""
    if not message.content_blocks:
        return message
    if not hasattr(session, "validate_input"):
        raise ModelError("This adapter does not accept attachments yet. Remove the attachments or switch models.")
    try:
        session.validate_input(message)
    except PdfExtractionRequired:
        if consent is None or not consent():
            raise ModelError("PDF text extraction requires consent. Remove the PDF or add its text manually.") from None
        converted = tuple(_extract_pdf(part) if isinstance(part, PdfBlock) else part for part in message.content_blocks)
        message = UserMessage.from_blocks(converted)
        session.validate_input(message)
    return message


def _extract_pdf(part: PdfBlock) -> TextBlock:
    # Poppler pdftotext(1), checked 2026-12-01: '-' reads stdin/writes stdout.
    # Keep page boundaries to route longer documents to paged reading.
    try:
        process = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", "-l", "11", "-", "-"],
            input=part.data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True,
        )
        text = process.stdout.decode("utf-8")
    except FileNotFoundError:
        raise ModelError("Install Poppler's pdftotext or supply the extracted text manually.") from None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise ModelError("Local PDF extraction failed. Remove the file or provide its text manually.") from None
    if text.count("\f") > 10:
        raise ModelError("This PDF exceeds 10 pages. Select a page range instead.")
    if not text.strip():
        raise ModelError("No text was found in this PDF. Provide text or an image of the relevant page.")
    return TextBlock(text)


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
        if (submitted_user is not None and tail is submitted_user and index < len(tail.content_blocks)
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
