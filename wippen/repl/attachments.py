"""Read explicit terminal attachments before committing a new user message."""

import re
import shlex
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from ..core.attachments import ImageBlock, MediaBlock
from ..core.messages import Conversation, ModelError, ToolMessage, UserMessage
from ..tools.attachments import ATTACHMENT_SUFFIXES, image_from_bytes, read_attachment, shrink_image
from ..tools.workspace import ReadError, Workspace


# The adapters log sanitized HTTP diagnostics. Require the status instead of
# guessing from words like "image", which can occur in an unrelated error.
_REQUEST_REFUSAL = re.compile(r"\bHTTP (?:400|413|415|422)\b")


def attachment_paths(workspace: Workspace, text: str) -> tuple[Path, ...] | None:
    """Recognize prompts made entirely of paths, including escaped terminal drops."""
    text = text.strip()
    if not text:
        return None
    # A single unquoted path from a clipboard can contain spaces.
    if Path(text).suffix.casefold() in ATTACHMENT_SUFFIXES:
        try:
            direct = workspace.resolve(text)
        except ReadError:
            pass
        else:
            if direct.is_file() and direct.suffix.casefold() in ATTACHMENT_SUFFIXES:
                return (direct,)
    try:
        paths = shlex.split(text)
    except ValueError:
        return None
    if not paths or any(Path(path).suffix.casefold() not in ATTACHMENT_SUFFIXES for path in paths):
        return None
    try:
        return tuple(workspace.resolve(path) for path in paths)
    except ReadError as exc:
        raise ModelError(f"Cannot attach this path. {exc}") from exc


def clipboard_image() -> ImageBlock | None:
    """Image clipboard reads are explicit. Ordinary terminal text paste remains available."""
    from PIL import Image, ImageGrab

    try:
        image = ImageGrab.grabclipboard()
        if not isinstance(image, Image.Image):
            return None
        with image, BytesIO() as output:
            image.save(output, format="PNG")
            return image_from_bytes(output.getvalue(), name="clipboard.png")
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None


def screenshot() -> MediaBlock:
    """Capture a selected area or window to a private, temporary file on macOS."""
    if sys.platform != "darwin":
        raise ModelError("/screenshot is available on macOS.")
    with TemporaryDirectory(prefix="wippen-screenshot-") as directory:
        path = Path(directory) / "screenshot.png"
        try:
            result = subprocess.run(["/usr/sbin/screencapture", "-i", "-x", str(path)], capture_output=True)
        except KeyboardInterrupt as exc:
            raise ModelError("Screenshot cancelled.") from exc
        except OSError as exc:
            raise ModelError("Could not start the macOS screenshot command.") from exc
        if result.returncode or not path.is_file():
            raise ModelError("No screenshot was captured. If you did not cancel, check Screen Recording permission for your terminal.")
        return read_attachment(path)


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


def is_request_refusal(name: str, data: dict) -> bool:
    """Use the existing preflight or failed-generation diagnostic without provider names."""
    if name == "model.finished":
        if data.get("message") is not None or data.get("partial_text") or data.get("first_output_ns") is not None:
            return False
        if data.get("normalized_stop_reason") != "error":
            return False
    elif name != "context.checked" or data.get("status") != "context_count_error":
        return False
    error = data.get("error")
    return isinstance(error, str) and bool(_REQUEST_REFUSAL.search(error))
