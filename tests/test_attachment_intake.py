import io
import json
import os
import random
import unittest
from base64 import b64decode
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from test_repl import MockAnthropic, events_of, sse
from catalog_fixture import cli_main
from wippen import cli
from wippen.core.attachments import TextBlock
from wippen.core.messages import Conversation, ModelError, UserMessage
from wippen.providers.presets import InputCapabilities
from wippen.repl.attachments import attachment_paths, clipboard_image, screenshot
from wippen.tools.attachments import image_from_bytes, image_size, read_attachment, resize_new_images
from wippen.tools.workspace import Workspace


def png(size):
    with Image.new("RGB", size) as image, BytesIO() as stream:
        image.save(stream, format="PNG")
        return stream.getvalue()


class AttachmentIntakeTests(unittest.TestCase):
    def test_one_shot_image_flags_preserve_order_in_wire_and_archive(self):
        mock = MockAnthropic(sse("end_turn", text="Compared."))
        images = (png((2, 2)), png((3, 3)))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in zip(("a.png", "b.png"), images):
                (root / name).write_bytes(data)
            output = io.StringIO()
            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture"}, clear=True),
                patch.object(cli, "load_dotenv"), patch("anthropic.Anthropic", return_value=mock.client),
                redirect_stdout(output), redirect_stderr(io.StringIO()),
            ):
                code = cli_main([
                    "--provider", "anthropic", "--workdir", tmp, "--log-dir", str(root / "logs"),
                    "--image", "b.png", "--image", "a.png", "Compare these images.",
                ])
            self.assertEqual(code, 0)
            content = mock.requests[0]["messages"][0]["content"]
            self.assertEqual(content[0], {"type": "text", "text": "Compare these images."})
            self.assertEqual([b64decode(block["source"]["data"]) for block in content[1:]], [images[1], images[0]])
            first = events_of(Path(json.loads(output.getvalue())["event_log"]))[0]
            self.assertEqual(first["version"], 2)
            self.assertEqual([block["name"] for block in first["data"]["task_blocks"][1:]], ["b.png", "a.png"])

    def test_image_flag_rejects_nonimage_or_outside_file_before_opening_client(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            (root / "outside.png").write_bytes(png((2, 2)))
            (work / "doc.pdf").write_bytes(b"%PDF-1.4\n")
            for path, expected in (("doc.pdf", "Choose a PNG, JPEG, GIF or WebP image"), ("../outside.png", "outside the working directory")):
                with (
                    self.subTest(path=path), patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture"}, clear=True),
                    patch.object(cli, "load_dotenv"), patch("anthropic.Anthropic") as client,
                    redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as output,
                ):
                    code = cli_main(["--provider", "anthropic", "--workdir", str(work), "--image", path, "Check."])
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("PDF", stderr.getvalue())
                payload = json.loads(output.getvalue())
                self.assertEqual((code, payload["stop_reason"], payload["event_log"]), (1, "input_refused", None))
                client.assert_not_called()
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

    def test_mpo_is_jpeg_and_unknown_image_format_is_a_model_error(self):
        with Image.new("RGB", (3, 3)) as first, Image.new("RGB", (3, 3), "red") as second, BytesIO() as stream:
            first.save(stream, format="MPO", save_all=True, append_images=[second])
            data = stream.getvalue()
        with Image.open(BytesIO(data)) as image:
            self.assertEqual(image.format, "MPO")
        self.assertEqual(image_from_bytes(data).media_type, "image/jpeg")
        source = image_from_bytes(data)
        session = SimpleNamespace(input_capabilities=InputCapabilities(image_edge_limits=((1, 2),)))
        resized, = resize_new_images(UserMessage.from_blocks((source,)), None, session).content_blocks
        self.assertEqual(resized.media_type, "image/jpeg")
        with Image.open(BytesIO(resized.data)) as image:
            self.assertEqual((image.size, image.format), ((2, 2), "JPEG"))
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 0))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "multi.mpo"
            path.write_bytes(data)
            self.assertEqual(read_attachment(path, images_only=True).media_type, "image/jpeg")
        with Image.new("RGB", (1, 1)) as picture, BytesIO() as stream:
            picture.save(stream, format="BMP")
            with self.assertRaisesRegex(ModelError, "readable"):
                image_from_bytes(stream.getvalue())

    def test_references_are_resolved_by_reference_expansion_and_not_bare_path_intake(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "@literal.png").write_bytes(png((2, 2)))
            self.assertIsNone(attachment_paths(Workspace(root), "@literal.png @another.png"))
            self.assertIsNone(attachment_paths(Workspace(root), "@literal.png"))
            (root / "a.png").write_bytes(png((2, 2)))
            (root / "a.png @literal.png").write_bytes(png((2, 2)))
            self.assertIsNone(attachment_paths(Workspace(root), "a.png @literal.png"))

    def test_clipboard_handles_missing_backend_and_resizes_large_still(self):
        with patch("PIL.ImageGrab.grabclipboard", side_effect=NotImplementedError):
            with self.assertRaisesRegex(ModelError, "Clipboard images are unavailable"):
                clipboard_image()
        with patch("PIL.ImageGrab.grabclipboard", return_value=None):
            self.assertIsNone(clipboard_image())
        pixels = random.Random(3).randbytes(32 * 32 * 3)
        with patch("PIL.ImageGrab.grabclipboard", return_value=Image.frombytes("RGB", (32, 32), pixels)), \
                patch("wippen.tools.attachments.ATTACHMENT_LIMIT", 400):
            received = clipboard_image()
        self.assertLessEqual(len(received.data), 400)
        self.assertLess(max(image_size(received)), 32)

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
