import random
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from wippen.core.attachments import TextBlock
from wippen.core.messages import Conversation, ModelError, UserMessage
from wippen.providers.presets import InputCapabilities
from wippen.repl.attachments import resize_new_images, screenshot
from wippen.tools.attachments import image_from_bytes, read_attachment


def png(size):
    with Image.new("RGB", size) as image, BytesIO() as stream:
        image.save(stream, format="PNG")
        return stream.getvalue()


class AttachmentIntakeTests(unittest.TestCase):
    def test_byte_limit_shrinks_still_images_but_rejects_oversize_pdfs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            picture, document = root / "noise.png", root / "large.pdf"
            pixels = random.Random(0).randbytes(32 * 32 * 3)
            with Image.frombytes("RGB", (32, 32), pixels) as image:
                image.save(picture)
            document.write_bytes(b"%PDF-1.4\n" + b"x" * 400)
            with patch("wippen.tools.attachments.ATTACHMENT_LIMIT", 400):
                reduced = read_attachment(picture)
                self.assertLessEqual(len(reduced.data), 400)
                self.assertEqual(reduced.media_type, "image/png")
                with Image.open(BytesIO(reduced.data)) as image:
                    self.assertLess(max(image.size), 32)
                with self.assertRaisesRegex(ModelError, "20 MB"):
                    read_attachment(document)

    def test_resize_uses_the_window_limit_without_touching_previous_bytes(self):
        first = image_from_bytes(png((4, 4)))
        newest = image_from_bytes(png((20, 10)), name="new.png")
        committed = UserMessage.from_blocks((first,))
        previous = Conversation.start(committed)
        candidate = UserMessage.from_blocks((TextBlock("Compare"), newest))
        session = SimpleNamespace(input_capabilities=InputCapabilities(image_edge_limits=((1, 12), (2, 8))))
        prepared = resize_new_images(candidate, previous, session)
        text, resized = prepared.content_blocks
        self.assertEqual((text.text, resized.name), ("Compare", "new.png"))
        with Image.open(BytesIO(resized.data)) as image:
            self.assertEqual(image.size, (8, 4))
        self.assertIs(previous.messages[0], committed)
        self.assertIs(candidate.content_blocks[1], newest)

    def test_screenshot_reads_selected_bytes_and_removes_the_temporary_file(self):
        data = png((2, 2))

        def capture(argv, *, capture_output):
            self.assertEqual(argv[:3], ["/usr/sbin/screencapture", "-i", "-x"])
            Path(argv[-1]).write_bytes(data)
            return SimpleNamespace(returncode=0)

        with (
            patch("wippen.repl.attachments.sys.platform", "darwin"),
            patch("wippen.repl.attachments.subprocess.run", side_effect=capture) as command,
        ):
            self.assertEqual(screenshot().data, data)
            self.assertFalse(Path(command.call_args.args[0][-1]).exists())

    def test_screenshot_handles_cancel_or_permission_failure(self):
        with (
            patch("wippen.repl.attachments.sys.platform", "darwin"),
            patch("wippen.repl.attachments.subprocess.run", return_value=SimpleNamespace(returncode=0)),
            self.assertRaisesRegex(ModelError, "Screen Recording permission"),
        ):
            screenshot()
