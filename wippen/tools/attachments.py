"""Read supported attachment files and prepare new image bytes."""

import os
import stat
import struct
import sys
import warnings
from dataclasses import replace
from io import BytesIO
from pathlib import Path

from ..core.attachments import ImageBlock, MediaBlock, PdfBlock, text_projection
from ..core.messages import Conversation, ModelError, ToolMessage, UserMessage


ATTACHMENT_LIMIT = 20_000_000
MIN_BUDGET_IMAGE_EDGE = 256
ATTACHMENT_SUFFIXES = frozenset({".gif", ".jpeg", ".jpg", ".mpo", ".pdf", ".png", ".webp"})
_IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
_IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "MPO": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}


def _image_media_type(format: str | None) -> str:
    media_type = _IMAGE_TYPES.get(format)
    if media_type is None:
        raise ModelError("Choose a PNG, JPEG, GIF or WebP image.")
    return media_type


def _open_regular(path: str, flags: int) -> int:
    # Check the opened descriptor. A file replaced by a FIFO or symlink
    # between workspace resolution and open should fail without blocking.
    if sys.platform == "win32":
        from ..safety.windows_paths import open_regular
        return open_regular(Path(path))
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def read_attachment(path: Path, *, images_only: bool = False) -> MediaBlock:
    """Read media from a regular file and bound the bytes entering the conversation."""
    suffix = path.suffix.casefold()
    if images_only and (suffix not in ATTACHMENT_SUFFIXES or suffix == ".pdf"):
        raise ModelError("Choose a PNG, JPEG, GIF or WebP image.")
    if suffix not in ATTACHMENT_SUFFIXES:
        raise ModelError("Choose a PNG, JPEG, GIF, WebP or PDF file.")
    name = path.name if path.name.isprintable() and "\\" not in path.name else None
    is_pdf = suffix == ".pdf"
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


def image_from_bytes(data: bytes, *, name: str | None = None, resize_oversize: bool = False) -> ImageBlock:
    """Identify the actual encoding. Pillow stays lazy for text-only sessions."""
    if len(data) > ATTACHMENT_LIMIT:
        if resize_oversize:
            with BytesIO(data) as stream:
                return _resize_image(stream, name=name)
        raise ModelError("The image exceeds 20 MB. Choose a smaller image.")
    from PIL import Image

    try:
        with warnings.catch_warnings(), BytesIO(data) as stream:
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=_IMAGE_FORMATS) as image:
                media_type = _image_media_type(image.format)
                image.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The attachment is not a readable PNG, JPEG, GIF or WebP image.") from exc
    return ImageBlock(data, media_type, name)


def image_size(block: ImageBlock) -> tuple[int, int]:
    """Read dimensions without decoding the complete image."""
    from PIL import Image

    try:
        with warnings.catch_warnings(), BytesIO(block.data) as stream:
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=_IMAGE_FORMATS) as image:
                if _image_media_type(image.format) != block.media_type:
                    raise ModelError("The declared image type does not match its contents.")
                return image.size
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The image dimensions could not be read.") from exc


def shrink_image(block: ImageBlock, edge: int | None, *, max_bytes: int | None = None,
                 short_edge: int | None = None, min_budget_edge: int = 1) -> ImageBlock:
    """Keep original bytes unless a newly admitted image exceeds a limit."""
    max_bytes = min(ATTACHMENT_LIMIT, max_bytes) if max_bytes is not None else ATTACHMENT_LIMIT
    if max_bytes < 1:
        raise ModelError("The request has no remaining image payload allowance.")
    with BytesIO(block.data) as stream:
        return _resize_image(
            stream, name=block.name, edge=edge, short_edge=short_edge, max_bytes=max_bytes,
            original=block, min_budget_edge=min_budget_edge,
        )


def _resize_image(stream, *, name: str | None, edge: int | None = None, short_edge: int | None = None,
                  max_bytes: int | None = None, original: ImageBlock | None = None, min_budget_edge: int = 1) -> ImageBlock:
    """Encode an oversized still image within the byte and dimension limits."""
    max_bytes = ATTACHMENT_LIMIT if max_bytes is None else max_bytes
    from PIL import Image, ImageOps

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=_IMAGE_FORMATS) as image:
                if (original is not None and _image_media_type(image.format) != original.media_type):
                    raise ModelError("The declared image type does not match its contents.")
                if (original is not None and len(original.data) <= max_bytes
                        and (edge is None or max(image.size) <= edge)
                        and (short_edge is None or min(image.size) <= short_edge)):
                    return original
                output_format = image.format
                if output_format == "MPO":
                    # Keep the primary photograph when a multi-picture JPEG must be resized.
                    image.seek(0)
                    output_format = "JPEG"
                elif getattr(image, "is_animated", False):
                    raise ModelError("Reduce the size of the animated image before attaching it.")
                # Apply EXIF orientation before changing dimensions. The final
                # archive holds the re-encoded bytes actually sent to the model.
                try:
                    oriented = ImageOps.exif_transpose(image)
                except (struct.error, TypeError) as exc:
                    raise ModelError("The image has invalid EXIF orientation data.") from exc
                with oriented as resized, BytesIO() as output:
                    if short_edge is not None:
                        width, height = resized.size
                        bounds = (edge, short_edge) if width >= height else (short_edge, edge)
                        resized.thumbnail(bounds, Image.Resampling.LANCZOS)
                    elif edge is not None:
                        resized.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                    # The provider's dimension cap applies before the minimum
                    # useful size. A source smaller than the floor can stay small.
                    floor = min(min_budget_edge, max(resized.size))
                    while True:
                        output.seek(0)
                        output.truncate()
                        resized.save(output, format=output_format, optimize=True)
                        encoded = output.getvalue()
                        if len(encoded) <= max_bytes:
                            return ImageBlock(encoded, _image_media_type(output_format), name)
                        longest = max(resized.size)
                        if longest <= floor:
                            if min_budget_edge > 1:
                                raise ModelError("The remaining image payload cannot fit a useful image.")
                            raise ModelError(f"The image could not fit within {max_bytes:,} bytes.")
                        next_edge = max(floor, longest * 3 // 4)
                        resized.thumbnail((next_edge, next_edge), Image.Resampling.LANCZOS)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The image could not be resized. Choose a smaller image.") from exc


def window_images(conversation: Conversation | None) -> list[ImageBlock]:
    """List images explicitly represented by the core window, in wire order."""
    images = []
    for message in conversation.messages if conversation is not None else ():
        if isinstance(message, UserMessage):
            images.extend(part for part in message.content_blocks if isinstance(part, ImageBlock))
        elif isinstance(message, ToolMessage):
            images.extend(part for result in message.results for part in result.content_blocks if isinstance(part, ImageBlock))
    return images


def encoded_image_bytes(images: list[ImageBlock]) -> int:
    """Count the base64 data in an inline request without encoding it."""
    return sum(4 * ((len(part.data) + 2) // 3) for part in images)


def resize_new_images(message: UserMessage, previous: Conversation | None, session) -> UserMessage:
    """Select the bound for this window but change only the uncommitted input."""
    caps = getattr(session, "input_capabilities", None)
    count = sum(isinstance(part, ImageBlock) for part in message.content_blocks)
    if caps is None or not count:
        return message
    committed = window_images(previous)
    total = len(committed) + count
    edge = caps.image_edge_limit(total)
    capacity = caps.image_request_bytes
    remaining = capacity - encoded_image_bytes(committed) if capacity is not None else None
    if caps.max_images is not None and total > caps.max_images:
        raise ModelError(f"This endpoint accepts at most {caps.max_images} images in one request.")
    short = None
    if edge is None and caps.preferred_image_size is not None:
        edge, short = caps.preferred_image_size
    if edge is None and caps.image_bytes is None and remaining is None:
        return message
    blocks = []
    for part in message.content_blocks:
        if isinstance(part, ImageBlock):
            byte_limit = caps.image_bytes
            min_budget_edge = 1
            if remaining is not None:
                per_image = 3 * (remaining // (4 * count))
                if per_image < min(ATTACHMENT_LIMIT, byte_limit or ATTACHMENT_LIMIT):
                    byte_limit = per_image
                    min_budget_edge = MIN_BUDGET_IMAGE_EDGE
            if edge is not None or (byte_limit is not None and len(part.data) > byte_limit):
                part = shrink_image(part, edge, max_bytes=byte_limit, short_edge=short, min_budget_edge=min_budget_edge)
            if remaining is not None:
                remaining -= encoded_image_bytes([part])
            count -= 1
        blocks.append(part)
    blocks = tuple(blocks)
    if blocks == message.content_blocks:
        return message
    return replace(message, text=text_projection(blocks), content_blocks=blocks)
