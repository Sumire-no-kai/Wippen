import unittest

import anthropic
import httpx2
import openai

from wippen.providers.media_rejection import classify_media_rejection, classify_messages_media_rejection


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
        # A generic code is not attributed, even when the message names an image.
        self.assertIsNone(classify_media_rejection(http_error(openai, 422, detail), request, {id(chat_image): (0, 0, None)}))
        detail["code"] = "invalid_image_format"
        error = classify_media_rejection(http_error(openai, 422, detail), request, {id(chat_image): (0, 0, None)})
        self.assertEqual((error.message_index, error.block_index, error.call_id), (0, 0, None))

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

    def test_anthropic_unstructured_diagnostics_never_identify_a_new_part(self):
        image = {"type": "image", "source": {"type": "base64", "data": "bytes"}}
        request = {"messages": [{"content": [image]}]}
        for message in (
            "messages.0.content.0.source.data: Invalid image.", "Invalid image.", "The field messages.0.content.0: invalid image.",
            "messages.0.content.0: Invalid model.", "messages.0.content.0: Image exceeds token budget.",
            "messages.0.content.0.document.source.data: Invalid image.",
        ):
            detail = {"type": "invalid_request_error", "message": message}
            with self.subTest(message=message):
                self.assertIsNone(classify_messages_media_rejection(http_error(anthropic, 400, detail), request,
                                                          {id(image): (0, 0, None)}))

    def test_messages_locator_uses_exact_registered_image_in_a_tool_result(self):
        image = {"type": "image", "source": {"type": "base64", "data": "private bytes"}}
        request = {"messages": [{"content": [
            {"type": "tool_result", "content": [dict(image), image]},
        ]}]}
        locations = {id(image): (3, 4, "preview")}
        for index, expected in ((0, None), (1, (3, 4, "preview")), (2, None)):
            detail = {"type": "invalid_request_error",
                      "message": f"messages.0.content.0.tool_result.content.{index}.image.source.base64: private"}
            rejection = classify_messages_media_rejection(http_error(anthropic, 400, detail), request, locations)
            with self.subTest(index=index):
                if expected is None:
                    self.assertIsNone(rejection)
                else:
                    self.assertEqual((rejection.message_index, rejection.block_index, rejection.call_id), expected)
                    self.assertNotIn("private", str(rejection))
