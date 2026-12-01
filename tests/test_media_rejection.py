import unittest

import anthropic
import httpx2
import openai

from wippen.media_rejection import classify_media_rejection


def http_error(sdk, status, detail):
    request = httpx2.Request("POST", "https://example.test/")
    response = httpx2.Response(status, request=request)
    body = {"type": "error", "error": detail} if sdk is anthropic else detail
    return sdk.APIStatusError("private provider text", response=response, body=body)


class MediaRejectionTests(unittest.TestCase):
    def setUp(self):
        self.image = {"type": "input_image", "image_url": "private encoded bytes"}
        self.pdf = {"type": "input_file", "file_data": "private PDF bytes"}
        self.request = {"input": [
            {"role": "user", "content": [dict(self.image)]},  # An untracked, identical native checkpoint.
            {"type": "function_call_output", "output": [
                {"type": "input_text", "text": "private text"}, self.image, self.pdf,
            ]},
        ]}
        self.locations = {id(self.image): (2, 4, "call_preview"), id(self.pdf): (2, 6, "call_preview")}

    def test_responses_and_chat_parameters_match_only_the_encoded_block(self):
        for path, code, index in (("input[1].output[1].image_url", "invalid_image_url", 4),
                                  ("input.1.output.2.file_data", "invalid_file", 6)):
            with self.subTest(path=path):
                detail = {"type": "invalid_request_error", "code": code, "param": path, "message": "private"}
                error = classify_media_rejection(http_error(openai, 400, detail), self.request, self.locations)
                self.assertEqual((error.message_index, error.block_index, error.call_id), (2, index, "call_preview"))
                self.assertNotIn("private", str(error))
        chat_image = {"type": "image_url", "image_url": {"url": "private bytes"}}
        request = {"messages": [{"role": "user", "content": [chat_image]}]}
        detail = {"type": "invalid_request_error", "code": "invalid_value",
                  "param": "messages[0].content[0].image_url.url", "message": "Unsupported image format."}
        error = classify_media_rejection(http_error(openai, 422, detail), request, {id(chat_image): (0, 0, None)})
        self.assertEqual((error.message_index, error.block_index, error.call_id), (0, 0, None))

    def test_anthropic_validation_prefix_resolves_nested_tool_result(self):
        image = {"type": "image", "source": {"type": "base64", "data": "private data"}}
        request = {"messages": [{"content": [{"type": "tool_result", "content": [{"type": "text"}, image]}]}]}
        for path in ("messages.0.content.0.content.1.source.data",
                     "messages.0.content.0.tool_result.content.1.image.source.base64.data"):
            detail = {"type": "invalid_request_error", "message": f"{path}: Invalid base64 image: private data"}
            error = classify_media_rejection(http_error(anthropic, 400, detail), request, {id(image): (3, 5, "b")})
            self.assertEqual((error.message_index, error.block_index, error.call_id), (3, 5, "b"))
            self.assertNotIn("private", str(error))

    def test_ambiguous_and_unattributed_diagnostics_retain_input(self):
        base = {"type": "invalid_request_error", "code": "invalid_image", "message": "Invalid image.",
                "param": "input[1].output[1]"}
        cases = [
            {"param": None}, {"param": "input"}, {"param": "input[1].output"},
            {"param": "input[0].content[0]"}, {"param": "input[1].output[0].text"},
            {"param": "input[1].output[2]"}, {"param": "input[1].output[1].nonexistent"},
            {"param": "input[1].output[-1]"}, {"param": "input[1].output[9000000]"},
            {"param": "input[1].output[1] ignored"}, {"code": "context_length_exceeded"},
            {"type": "authentication_error"}, {"type": "internal_error"}, {"type": []},
            {"code": {"invalid": True}}, {"code": None, "message": "Bad request"},
            {"code": None, "message": "Image exceeds the available context window"},
            {"code": None, "message": "Invalid authorization for this image header."},
            {"code": None, "message": "Unsupported parameter. The request also contains images."},
            {"code": "invalid_value", "message": "The PDF file is not supported"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                error = http_error(openai, 400, base | overrides)
                self.assertIsNone(classify_media_rejection(error, self.request, self.locations))
        for status in (200, 401, 403, 413, 429, 500, 503):
            with self.subTest(status=status):
                self.assertIsNone(classify_media_rejection(http_error(openai, status, base), self.request, self.locations))
        self.assertIsNone(classify_media_rejection(TimeoutError(), self.request, self.locations))

    def test_anthropic_refuses_only_when_validation_explicitly_identifies_the_media(self):
        image = {"type": "image", "source": {"type": "base64", "data": "bytes"}}
        request = {"messages": [{"content": [image]}]}
        for message in (
            "Invalid image.", "The field messages.0.content.0: invalid image.",
            "messages.0.content.0: Invalid model.", "messages.0.content.0: Image exceeds token budget.",
            "messages.0.content.0.document.source.data: Invalid image.",
        ):
            detail = {"type": "invalid_request_error", "message": message}
            with self.subTest(message=message):
                self.assertIsNone(classify_media_rejection(http_error(anthropic, 400, detail), request,
                                                          {id(image): (0, 0, None)}))
