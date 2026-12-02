"""Inspect the JSON that the installed SDKs send across a two-request tool exchange."""

import io
import json
import unittest
from io import BytesIO
from base64 import b64encode
from hashlib import sha256

import anthropic
import httpx2
from openai import OpenAI
from PIL import Image

import test_chat_completions as chat
import test_openai_responses as responses
from test_repl_features import sse as messages_sse
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.core.attachments import ImageBlock, PdfBlock, TextBlock
from wippen.providers.chat_completions import ChatCompletionsSession
from wippen.core.messages import replace_tool_media
from wippen.core.messages import Conversation, MediaRejected, ModelError, ToolMessage, ToolResult, UserMessage
from wippen.providers.openai_responses import ResponsesSession

def image_block(edge=1, fmt="PNG"):
    raw = io.BytesIO()
    with Image.new("RGB", (edge, 1)) as image:
        image.save(raw, format=fmt)
    return ImageBlock(raw.getvalue(), Image.MIME[fmt])


IMAGE = image_block()
PDF = PdfBlock(b"fixture pdf")
DOCUMENT_NAME = "attachment-" + sha256(PDF.data).hexdigest() + ".pdf"
IMAGE_DATA = b64encode(IMAGE.data).decode()
PDF_URL = "data:application/pdf;base64," + b64encode(PDF.data).decode()
SESSIONS = {
    "anthropic": (AnthropicSession, anthropic.Anthropic),
    "openai": (ResponsesSession, OpenAI),
    "chat-completions": (ChatCompletionsSession, OpenAI),
}


class MediaAdapterTests(unittest.TestCase):
    def session(self, protocol, handler, *, url="https://example.invalid/v1", model="fixture"):
        session_type, client_type = SESSIONS[protocol]
        client = client_type(
            base_url=url, api_key="test", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        )
        self.addCleanup(client.close)
        return session_type(client, model, "Stable instructions")

    def test_mixed_user_parts_and_tool_continuation_on_the_wire(self):
        for protocol in SESSIONS:
            with self.subTest(protocol=protocol):
                if protocol == "anthropic":
                    replies = [messages_sse("tool_use", tool=("read", "read_file", {"path": "x"})),
                               messages_sse("end_turn", text="ok")]
                elif protocol == "openai":
                    replies = [responses.sse(responses.terminal([responses.REASONING, responses.CALL])),
                               responses.sse(responses.terminal([responses.ANSWER]))]
                else:
                    replies = [chat.tool_stream(), chat.stream(chat.chunk({"content": "ok"}), chat.chunk(finish="stop"))]
                sent = []
                counts = []

                def handle(request):
                    body = json.loads(request.content)
                    if request.url.path.endswith(("/input_tokens", "/count_tokens")):
                        counts.append(body)
                        return httpx2.Response(200, json={"object": "response.input_tokens", "input_tokens": 20})
                    sent.append(body)
                    return replies.pop(0)

                session = self.session(protocol, handle)
                parts = (TextBlock("look"), IMAGE, PDF, TextBlock("now"))
                user = UserMessage.from_blocks(parts)
                conv = Conversation.start(user)
                first = session.prepare(conv, allow_tools=True)
                if first.count_input:
                    first.count_input()
                assistant = first.send(lambda: None, lambda _: None).message
                result = session.normalize_tool_result(ToolResult.from_blocks(assistant.calls[0].id, parts, True))
                continuation = conv.append(assistant).append(ToolMessage((result,)))
                following = session.prepare(continuation, allow_tools=False)
                if following.count_input:
                    following.count_input()
                following.send(lambda: None, lambda _: None)
                key = "input" if protocol == "openai" else "messages"
                first_wire, next_wire = [body[key] for body in sent]
                self.assertEqual(next_wire[:len(first_wire)], first_wire)
                self.assertEqual([body[key] for body in counts],
                                 [] if protocol == "chat-completions" else [first_wire, next_wire])
                self.assertEqual(sent[0]["tools"], sent[1]["tools"])
                content = first_wire[-1]["content"]
                if protocol == "anthropic":
                    self.assertEqual([b["type"] for b in content], ["text", "image", "document", "text"])
                    self.assertEqual(content[1]["source"], {"type": "base64", "media_type": "image/png", "data": IMAGE_DATA})
                    tool = next_wire[-2]["content"][0]
                    self.assertEqual((tool["content"], tool["is_error"], tool["tool_use_id"]),
                                     (content, True, assistant.calls[0].id))
                elif protocol == "openai":
                    self.assertEqual([b["type"] for b in content], ["input_text", "input_image", "input_file", "input_text"])
                    self.assertEqual(content[1], {"type": "input_image", "detail": "auto",
                                                  "image_url": "data:image/png;base64," + IMAGE_DATA})
                    self.assertEqual((content[2]["file_data"], content[2]["filename"]), (PDF_URL, DOCUMENT_NAME))
                    self.assertEqual(next_wire[-2]["output"], [{"type": "input_text", "text": result.as_text()}, *content[1:3]])
                else:
                    self.assertEqual([b["type"] for b in content], ["text", "image_url", "file", "text"])
                    self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64," + IMAGE_DATA)
                    self.assertEqual(content[2]["file"], {"filename": DOCUMENT_NAME, "file_data": PDF_URL})
                    self.assertEqual(result.content_blocks, ())
                    self.assertEqual(json.loads(next_wire[-2]["content"])["message"], result.text)
                    self.assertIn("[Attachment omitted: application/pdf", result.text)

    def test_successful_responses_tool_files_keep_names_and_block_order(self):
        bodies = []

        def respond(request):
            bodies.append(json.loads(request.content))
            return responses.sse(responses.terminal([responses.ANSWER]))

        session = self.session("openai", respond)
        named = PdfBlock(PDF.data, name="report.pdf")
        result = ToolResult.from_blocks("call_read", (IMAGE, TextBlock("caption"), named))
        conv = Conversation.start("Inspect").append(ToolMessage((result,)))
        session.prepare(conv, allow_tools=True).send(lambda: None, lambda _: None)
        item = bodies[0]["input"][-1]
        self.assertEqual(item["call_id"], "call_read")
        self.assertEqual(item["output"], [
            {"type": "input_image", "detail": "auto", "image_url": "data:image/png;base64," + IMAGE_DATA},
            {"type": "input_text", "text": "caption"},
            {"type": "input_file", "filename": "report.pdf", "file_data": PDF_URL},
        ])

    def test_capabilities_belong_to_the_endpoint_model_and_message_role(self):
        calls = []
        session = self.session("chat-completions", calls.append, url="https://api.deepseek.com", model="deepseek-v4-pro")
        with self.assertRaisesRegex(ModelError, "switch"):
            session.prepare(Conversation.start(UserMessage.from_blocks((IMAGE,))), allow_tools=True)
        with self.assertRaisesRegex(ModelError, "model with native PDF support"):
            session.validate_input(UserMessage.from_blocks((PDF,)))
        self.assertEqual(calls, [])
        for protocol, origin, model in (("openai", "https://api.openai.com/v1", "gpt-6.2-sol"),
                                        ("anthropic", "https://api.anthropic.com", "claude-haiku-5-5")):
            with self.subTest(protocol=protocol):
                native = self.session(protocol, calls.append, url=origin, model=model)
                self.assertEqual(native.input_capabilities.pdf_mode, "inline")
                with self.assertRaisesRegex(ModelError, "image/bmp"):
                    native.validate_input(UserMessage.from_blocks((ImageBlock(b"bmp", "image/bmp"),)))
                self.assertIsNone(self.session(protocol, calls.append, model=model).input_capabilities)

        wires = []
        def record(request):
            wires.append(json.loads(request.content)["messages"])
            return chat.stream(chat.chunk({"content": "ok"}), chat.chunk(finish="stop"))
        flash = self.session("chat-completions", record, url="https://api.deepseek.com", model="deepseek-flash")
        mixed = ToolResult.from_blocks("a", (TextBlock("detail"), PDF, IMAGE))
        normalized = flash.normalize_tool_result(mixed)
        self.assertTrue(normalized.is_error)
        self.assertEqual(normalized.content_blocks[-1], IMAGE)
        self.assertEqual(normalized.text, "detail[Attachment omitted: application/pdf is unsupported in tool results on this endpoint.]")
        conversation = Conversation.start("Inspect")
        with self.assertRaisesRegex(ModelError, "incompatible"):
            flash.prepare(conversation.append(ToolMessage((mixed,))), allow_tools=True)
        prepared = flash.prepare(conversation.append(ToolMessage((normalized,))), allow_tools=True)
        prepared.send(lambda: None, lambda _: None)
        tool = wires[0][-1]
        self.assertEqual((tool["role"], tool["tool_call_id"]), ("tool", "a"))
        self.assertEqual(tool["content"], [{"type": "text", "text": normalized.as_text()},
                                          {"type": "image_url", "image_url": {"url": "data:image/png;base64," + IMAGE_DATA}}])
        self.assertEqual(replace_tool_media(normalized, 2).content_blocks, ())

    def test_deepseek_edges_cover_the_whole_request_and_the_intake_boundary(self):
        session = self.session("chat-completions", self.fail, url="https://api.deepseek.com/v1", model="deepseek-flash")
        at_limit, too_wide = image_block(8192), image_block(8193)
        session.validate_input(UserMessage.from_blocks((at_limit,)))
        with self.assertRaisesRegex(ModelError, "8192"):
            session.validate_input(UserMessage.from_blocks((too_wide,)))
        for fmt in ("PNG", "GIF", "WEBP", "JPEG"):
            with self.subTest(fmt=fmt):
                session.validate_input(UserMessage.from_blocks((image_block(4096, fmt),) * 15))
        with self.assertRaisesRegex(ModelError, "4096"):
            session.validate_input(UserMessage.from_blocks((at_limit,) + (IMAGE,) * 14))
        window = Conversation.start(UserMessage.from_blocks((at_limit,) + (IMAGE,) * 13))
        session.validate_media_window(window)
        with self.assertRaisesRegex(ModelError, "4096"):
            session.prepare(window.append(ToolMessage((ToolResult.from_blocks("image", (IMAGE,)),))), allow_tools=True)
        normalized = session.normalize_tool_result(ToolResult.from_blocks("image", (too_wide, IMAGE)))
        self.assertFalse(normalized.is_error)
        with Image.open(BytesIO(normalized.content_blocks[0].data)) as resized:
            self.assertEqual(max(resized.size), 8192)
        self.assertEqual(normalized.content_blocks[-1], IMAGE)
        with self.assertRaisesRegex(ModelError, "could not be read"):
            session.validate_input(UserMessage.from_blocks((ImageBlock(b"broken", "image/png"),)))

    def test_tool_images_do_not_invalidate_history_or_already_logged_siblings(self):
        session = self.session("chat-completions", self.fail, url="https://api.deepseek.com", model="deepseek-flash")
        earlier = ToolResult.from_blocks("one", (IMAGE,))
        incoming = ToolResult.from_blocks("two", (TextBlock("thumbnail"), IMAGE, TextBlock("done")))
        window = Conversation.start(UserMessage.from_blocks((image_block(5000),) + (IMAGE,) * 12))
        self.assertIs(session.normalize_tool_result_in_window(earlier, window, ()), earlier)
        normalized = session.normalize_tool_result_in_window(incoming, window, (earlier,))
        self.assertTrue(normalized.is_error)
        self.assertEqual(normalized.call_id, "two")
        self.assertEqual(normalized.content_blocks, ())
        self.assertTrue(normalized.text.startswith("thumbnail[Attachment omitted:"))
        self.assertIn("4096", normalized.text)
        self.assertTrue(normalized.text.endswith("]done"))
        session.validate_media_window(window.append(ToolMessage((earlier, normalized))))
        self.assertEqual(len(window.messages[0].content_blocks), 13)
        self.assertEqual(earlier.content_blocks, (IMAGE,))

    def test_new_tool_images_share_the_edge_selected_for_the_whole_result(self):
        session = self.session("chat-completions", self.fail, url="https://api.deepseek.com", model="deepseek-flash")
        window = Conversation.start(UserMessage.from_blocks((IMAGE,) * 13))
        incoming = ToolResult.from_blocks("new", (image_block(5000), image_block(5000)))
        normalized = session.normalize_tool_result_in_window(incoming, window, ())
        self.assertFalse(normalized.is_error)
        self.assertEqual(len(normalized.content_blocks), 2)
        for block in normalized.content_blocks:
            with Image.open(BytesIO(block.data)) as resized:
                self.assertEqual(max(resized.size), 4096)
        session.validate_media_window(window.append(ToolMessage((normalized,))))

    def test_error_from_the_installed_sdk_identifies_only_the_offending_part(self):
        for protocol in SESSIONS:
            for status in (400, 503):
                with self.subTest(protocol=protocol, status=status):
                    if protocol == "anthropic":
                        error = {"type": "invalid_request_error",
                                 "message": ("messages.0.content.1.image.source.base64: image exceeds 10 MB "
                                             "maximum: 14420208 bytes > 10485760 bytes")}
                    else:
                        param = "input[0].content[1].image_url" if protocol == "openai" else "messages[1].content[1].image_url.url"
                        error = {"code": "invalid_image", "type": "invalid_request_error", "param": param, "message": "invalid image"}
                    session = self.session(protocol, lambda _: httpx2.Response(status, json={"error": error}))
                    conv = Conversation.start(UserMessage.from_blocks((TextBlock("see"), IMAGE)))
                    prepared = session.prepare(conv, allow_tools=True)
                    operations = [lambda: prepared.send(lambda: None, lambda _: None)]
                    if prepared.count_input:
                        operations.append(prepared.count_input)
                    for operation in operations:
                        with self.assertRaises(ModelError) as raised:
                            operation()
                        if status == 400:
                            rejection = raised.exception
                            self.assertIsInstance(rejection, MediaRejected)
                            self.assertEqual((rejection.message_index, rejection.block_index, rejection.call_id), (0, 1, None))
                        else:
                            self.assertNotIsInstance(raised.exception, MediaRejected)
