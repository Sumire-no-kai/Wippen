"""Immutable message content and per-session archives for its final bytes."""

import hashlib
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True)
class TextBlock:
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise ValueError("A text block requires a string.")


@dataclass(frozen=True)
class ImageBlock:
    data: bytes
    media_type: str
    name: str | None = None

    def __post_init__(self) -> None:
        _check_media(self.data, self.name)
        if not isinstance(self.media_type, str) or not re.fullmatch(r"image/[a-z0-9][a-z0-9.+-]*", self.media_type):
            raise ValueError("An image block requires an image MIME type.")


@dataclass(frozen=True)
class PdfBlock:
    data: bytes
    media_type: str = "application/pdf"
    name: str | None = None

    def __post_init__(self) -> None:
        _check_media(self.data, self.name)
        if self.media_type != "application/pdf":
            raise ValueError("A PDF block requires application/pdf.")


MediaBlock = ImageBlock | PdfBlock
ContentBlock = TextBlock | MediaBlock


def _check_media(data: bytes, name: str | None) -> None:
    if not isinstance(data, bytes) or not data:
        raise ValueError("An attachment requires nonempty immutable bytes.")
    if name is not None and (
        not isinstance(name, str) or not name or name in {".", ".."} or "/" in name or "\\" in name
        or not name.isprintable()
    ):
        raise ValueError("An attachment display name must be a single printable filename.")


def text_projection(blocks: tuple[ContentBlock, ...]) -> str:
    """Project mixed content for text-only summaries, preserving whitespace and block order."""
    if not isinstance(blocks, tuple) or any(not isinstance(b, (TextBlock, ImageBlock, PdfBlock)) for b in blocks):
        raise ValueError("Content blocks must be an immutable tuple of text, image or PDF blocks.")
    return "".join(block.text for block in blocks if isinstance(block, TextBlock))


class AttachmentStore:
    """Read and publish blobs relative to the log, without following archive symlinks."""

    suffix = ".attachments"
    subdirectories = ("sha256",)

    def __init__(self, log_path: Path):
        self.log_path = log_path

    @contextmanager
    def _directory(self, create: bool):
        # Anchor both traversals and the final file operation to already-open directory
        # descriptors. Checking resolved path strings first would leave a rename race.
        components = (self.log_path.stem + self.suffix, *self.subdirectories)
        if sys.platform == "win32":
            from ..safety.windows_paths import open_directory

            parent = self.log_path.parent.resolve(strict=True)
            with open_directory(parent.joinpath(*components),
                                create_from=len(parent.parts) if create else None) as directory:
                yield directory
            return
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = os.open(self.log_path.parent, flags)
            stack.callback(os.close, parent)
            for component in components:
                if create:
                    try:
                        os.mkdir(component, 0o700, dir_fd=parent)
                    except FileExistsError:
                        pass
                    # A previous writer may have created the entry without syncing it.
                    os.fsync(parent)
                parent = os.open(component, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            yield parent

    def _read(self, directory, digest: str, size: int) -> bytes:
        fd = (directory.open_file(digest) if sys.platform == "win32"
              else os.open(digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise ValueError("The archived attachment has an invalid type or size.")
            data = stream.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("The archived attachment does not match its digest.")
        return data

    def _verify_existing(self, directory, digest: str, size: int) -> None:
        # Here the metadata comes from the new bytes. A mismatch means the store on disk is damaged.
        try:
            self._read(directory, digest, size)
        except ValueError as exc:
            raise OSError("The existing attachment blob failed verification.") from exc

    def write(self, block: MediaBlock) -> dict:
        """Publish a private complete blob before returning a reference a writer may commit."""
        digest = hashlib.sha256(block.data).hexdigest()
        size = len(block.data)
        with self._directory(create=True) as directory:
            try:
                self._verify_existing(directory, digest, size)
            except FileNotFoundError:
                self._publish(directory, digest, block.data)
            if sys.platform != "win32":
                # Sync even on reuse: another writer may have linked the blob just now.
                os.fsync(directory)
        record = {
            "type": "image" if isinstance(block, ImageBlock) else "pdf",
            "media_type": block.media_type, "size_bytes": size, "sha256": digest,
        }
        if block.name is not None:
            record["name"] = block.name
        return record

    def _publish(self, directory, digest: str, data: bytes) -> None:
        temporary = ".pending-" + uuid4().hex
        if sys.platform == "win32":
            with directory.stage(temporary) as (stream, publish):
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                try:
                    publish(digest, replace=False)
                except FileExistsError:
                    self._verify_existing(directory, digest, len(data))
            return
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, digest, src_dir_fd=directory, dst_dir_fd=directory)
            except FileExistsError:
                self._verify_existing(directory, digest, len(data))
        finally:
            os.unlink(temporary, dir_fd=directory)

    def read(self, record: dict) -> MediaBlock:
        """Resolve only a validated digest, never a recorded display name or source path."""
        required = {"type", "media_type", "size_bytes", "sha256"}
        if not required <= record.keys():
            raise ValueError("Malformed attachment reference.")
        digest, size = record["sha256"], record["size_bytes"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid attachment digest.")
        if type(size) is not int or size < 1 or record["type"] not in ("image", "pdf"):
            raise ValueError("Invalid attachment type or size.")
        with self._directory(create=False) as directory:
            data = self._read(directory, digest, size)
        cls = ImageBlock if record["type"] == "image" else PdfBlock
        return cls(data, record["media_type"], record.get("name"))


def encode_blocks(blocks: tuple[ContentBlock, ...], store: AttachmentStore) -> list[dict]:
    return [{"type": "text", "text": b.text} if isinstance(b, TextBlock) else store.write(b) for b in blocks]


def decode_blocks(records: object, text: str, store: AttachmentStore) -> tuple[ContentBlock, ...]:
    """A recorded list must actually contain media and agree with its recorded text."""
    if not isinstance(records, list):
        raise ValueError("Malformed content block list.")
    blocks = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Malformed content block.")
        if record.get("type") == "text":
            blocks.append(TextBlock(record.get("text")))
        else:
            blocks.append(store.read(record))
    result = tuple(blocks)
    if not any(isinstance(b, (ImageBlock, PdfBlock)) for b in result) or text_projection(result) != text:
        raise ValueError("The content block list lacks media or disagrees with its text.")
    return result
