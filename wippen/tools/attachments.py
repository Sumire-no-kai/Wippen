"""Read supported attachment files and prepare new image bytes."""

import os
import stat
import warnings
from io import BytesIO
from pathlib import Path

from ..core.attachments import ImageBlock, MediaBlock, PdfBlock
from ..core.messages import Conversation, ModelError, ToolMessage, UserMessage


ATTACHMENT_LIMIT = 20_000_000
ATTACHMENT_SUFFIXES = frozenset({".gif", ".jpeg", ".jpg", ".pdf", ".png", ".webp"})
_IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}


def _open_regular(path: str, flags: int) -> int:
    # Check the opened descriptor. A file replaced by a FIFO or symlink
    # between workspace resolution and open should fail without blocking.
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def read_attachment(path: Path) -> MediaBlock:
    """Read media from a regular file and bound the bytes entering the conversation."""
    if path.suffix.casefold() not in ATTACHMENT_SUFFIXES:
        raise ModelError("Choose a PNG, JPEG, GIF, WebP or PDF file.")
    name = path.name if path.name.isprintable() and "\\" not in path.name else None
    is_pdf = path.suffix.casefold() == ".pdf"
    try:
        with open(path, "rb", opener=_open_regular) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ModelError("An attachment path must point to a regular file.")
            data = stream.read(ATTACHMENT_LIMIT + 1)
            if len(data) > ATTACHMENT_LIMIT and not is_pdf:
                stream.seek(0)
                return _resize_image(stream, name=name)
    except OSError as exc:
        raise ModelError("The attachment could not be read. Check that the file is accessible.") from exc
    if len(data) > ATTACHMENT_LIMIT:
        raise ModelError("The attachment exceeds 20 MB. Choose a smaller file.")
    if is_pdf:
        if not data.startswith(b"%PDF-"):
            raise ModelError("The attachment is not a PDF. Choose a valid PDF file.")
        return PdfBlock(data, name=name)
    return image_from_bytes(data, name=name)


def image_from_bytes(data: bytes, *, name: str | None = None) -> ImageBlock:
    """Identify the actual encoding. Pillow stays lazy for text-only sessions."""
    if len(data) > ATTACHMENT_LIMIT:
        raise ModelError("The image exceeds 20 MB. Choose a smaller image.")
    from PIL import Image

    try:
        with warnings.catch_warnings(), BytesIO(data) as stream:
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=tuple(_IMAGE_TYPES)) as image:
                media_type = _IMAGE_TYPES[image.format]
                image.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The attachment is not a readable PNG, JPEG, GIF or WebP image.") from exc
    return ImageBlock(data, media_type, name)


def shrink_image(block: ImageBlock, edge: int) -> ImageBlock:
    """Resize only a new image that exceeds a provider's declared edge limit."""
    with BytesIO(block.data) as stream:
        return _resize_image(stream, name=block.name, edge=edge, original=block)


def _resize_image(stream, *, name: str | None, edge: int | None = None, original: ImageBlock | None = None) -> ImageBlock:
    """Encode an oversized still image within both the byte and optional edge limit."""
    from PIL import Image, ImageOps

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=tuple(_IMAGE_TYPES)) as image:
                if original is not None and edge is not None and max(image.size) <= edge:
                    return original
                if getattr(image, "is_animated", False):
                    raise ModelError("Reduce the size of the animated image before attaching it.")
                # Apply EXIF orientation before changing dimensions. The final
                # archive holds the re-encoded bytes actually sent to the model.
                with ImageOps.exif_transpose(image) as resized, BytesIO() as output:
                    if edge is not None:
                        resized.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                    while True:
                        output.seek(0)
                        output.truncate()
                        resized.save(output, format=image.format, optimize=True)
                        encoded = output.getvalue()
                        if len(encoded) <= ATTACHMENT_LIMIT:
                            return ImageBlock(encoded, _IMAGE_TYPES[image.format], name)
                        longest = max(resized.size)
                        if longest <= 1:
                            raise ModelError("The image could not fit within 20 MB.")
                        next_edge = max(1, longest * 3 // 4)
                        resized.thumbnail((next_edge, next_edge), Image.Resampling.LANCZOS)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The image could not be resized. Choose a smaller image.") from exc


def resize_new_images(message: UserMessage, previous: Conversation | None, session) -> UserMessage:
    """Select the bound for this window but change only the uncommitted input."""
    caps = getattr(session, "input_capabilities", None)
    if caps is None or not caps.image_edge_limits:
        return message
    count = sum(isinstance(part, ImageBlock) for part in message.content_blocks)
    if not count:
        return message
    for earlier in previous.messages if previous is not None else ():
        if isinstance(earlier, UserMessage):
            count += sum(isinstance(part, ImageBlock) for part in earlier.content_blocks)
        elif isinstance(earlier, ToolMessage):
            count += sum(isinstance(part, ImageBlock) for result in earlier.results for part in result.content_blocks)
    edge = caps.image_edge_limit(count)
    if edge is None:
        return message
    return UserMessage.from_blocks(tuple(
        shrink_image(part, edge) if isinstance(part, ImageBlock) else part for part in message.content_blocks
    ))
