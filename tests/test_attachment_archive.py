import json
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.attachments import AttachmentStore, ImageBlock, PdfBlock, TextBlock, decode_blocks
from wippen.messages import Conversation, ToolMessage, ToolResult, UserMessage, message_record


class AttachmentArchiveTests(unittest.TestCase):
    def test_mixed_content_round_trip_and_owner_modes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = AttachmentStore(root / "parent.jsonl")
            image = ImageBlock(b"final bytes", "image/png")
            pdf = PdfBlock(b"%PDF-1.7", name="report.pdf")
            blocks = (TextBlock(" first "), image, TextBlock("second\n"), pdf, image)
            msg = UserMessage.from_blocks(blocks)
            self.assertEqual(Conversation.start(msg).task, " first second\n")
            record = message_record(msg, store)
            self.assertNotIn("final bytes", json.dumps(record))
            self.assertNotIn("name", record["content_blocks"][1])
            self.assertEqual(decode_blocks(record["content_blocks"], msg.text, store), blocks)
            blobs = root / "parent.attachments" / "sha256"
            self.assertEqual(len(list(blobs.iterdir())), 2)
            for path in (blobs.parent, blobs, *blobs.iterdir()):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
            tool = ToolResult.from_blocks("call", blocks, True)
            self.assertEqual(message_record(ToolMessage((tool,)), store)["results"][0]["content_blocks"],
                             record["content_blocks"])
            child = AttachmentStore(root / "child.jsonl")
            self.assertEqual(child.write(image), record["content_blocks"][1])
            (root / "child.attachments" / "sha256" / record["content_blocks"][1]["sha256"]).unlink()
            self.assertEqual(store.read(record["content_blocks"][1]), image)

    def test_text_only_projection_keeps_existing_wire_shape(self):
        message = UserMessage.from_blocks((TextBlock("a"), TextBlock(" b")))
        self.assertEqual(message_record(message), {"role": "user", "kind": "input", "text": "a b"})
        with self.assertRaises(ValueError):
            UserMessage("wrong", content_blocks=(ImageBlock(b"x", "image/png"),))
        for name in ("..", "foo/bar.pdf", "a\\b", "a\nb", ""):
            with self.subTest(name=name), self.assertRaises(ValueError):
                PdfBlock(b"x", name=name)

    def test_rejects_bad_paths_corruption_and_record_metadata(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = AttachmentStore(root / "a.jsonl")
            record = store.write(ImageBlock(b"bytes", "image/png"))
            blob = root / "a.attachments" / "sha256" / record["sha256"]
            for override in ({"sha256": "../x"}, {"size_bytes": True}, {"size_bytes": 1}, {"type": "url"},
                             {"path": "/tmp/data"}, {"name": "../private"}):
                with self.subTest(override=override), self.assertRaises(ValueError):
                    store.read(record | override)
            with self.assertRaises(ValueError):
                decode_blocks([record], "mismatch", store)
            blob.write_bytes(b"other")
            with self.assertRaises(ValueError):
                store.read(record)
            blob.unlink()
            blob.symlink_to(root / "missing")
            with self.assertRaises(OSError):
                store.read(record)
            with self.assertRaises(OSError):
                store.write(ImageBlock(b"bytes", "image/png"))
            for link in ("b.attachments", "c.attachments/sha256"):
                path = root / link
                path.parent.mkdir(exist_ok=True)
                path.symlink_to(root)
                bad_store = AttachmentStore(root / (link[0] + ".jsonl"))
                with self.assertRaises(OSError):
                    bad_store.write(PdfBlock(b"x"))
            blob.unlink()
            os.mkfifo(blob)
            with self.assertRaises(ValueError):
                store.read(record)
