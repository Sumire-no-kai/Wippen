"""Select the editable input from its original event."""

from dataclasses import dataclass

from .attachments import ImageBlock, MediaBlock, PdfBlock


@dataclass(frozen=True)
class InputDraft:
    text: str | None
    attachments: tuple[MediaBlock, ...] = ()
    # The input had media, but the record cannot say which of it the user staged.
    attachments_unknown: bool = False


def input_draft(data: dict, *, task: bool = False) -> InputDraft:
    """Reuse typed text and explicitly staged media, since references expand again.

    Writers record `draft_attachment_count` with every `typed` input. Without the
    count, the record predates it: media in the input may have been staged or
    may have come from a reference, so none of it is put back.
    """
    typed = data.get("typed")
    if not isinstance(typed, str):
        return InputDraft(None)
    blocks = data.get("task_blocks" if task else "content_blocks", ())
    if "draft_attachment_count" not in data:
        return InputDraft(typed, attachments_unknown=any(isinstance(block, (ImageBlock, PdfBlock)) for block in blocks))
    count = data["draft_attachment_count"]
    if type(count) is not int or not 0 <= count <= len(blocks):
        raise ValueError("Invalid draft attachment count.")
    staged = tuple(blocks[-count:]) if count else ()
    if any(not isinstance(block, (ImageBlock, PdfBlock)) for block in staged):
        raise ValueError("Draft attachments must be media.")
    return InputDraft(typed, staged)
