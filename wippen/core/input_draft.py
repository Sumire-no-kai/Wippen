"""Select the editable input from its original event."""

from dataclasses import dataclass

from .attachments import ImageBlock, MediaBlock, PdfBlock


@dataclass(frozen=True)
class InputDraft:
    text: str | None
    attachments: tuple[MediaBlock, ...] = ()


def input_draft(data: dict, *, task: bool = False) -> InputDraft:
    """Reuse typed text and explicitly staged media, since references expand again."""
    typed = data.get("typed")
    if not isinstance(typed, str):
        return InputDraft(None)
    blocks = data.get("task_blocks" if task else "content_blocks", ())
    count = data.get("draft_attachment_count", 0)
    if type(count) is not int or not 0 <= count <= len(blocks):
        raise ValueError("Invalid draft attachment count.")
    staged = tuple(blocks[-count:]) if count else ()
    if any(not isinstance(block, (ImageBlock, PdfBlock)) for block in staged):
        raise ValueError("Draft attachments must be media.")
    return InputDraft(typed, staged)
