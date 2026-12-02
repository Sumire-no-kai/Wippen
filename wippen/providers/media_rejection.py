"""Attribute an HTTP validation error to one attachment in the exact encoded request."""

import re

import anthropic
import openai

from ..core.messages import MediaRejected


# Checked 2026-12-01 against the pinned OpenAI SDK and the Responses API reference:
# https://developers.openai.com/api/reference/resources/responses/methods/create
# The OpenAI SDK unwraps the response envelope before exposing the error.
_IMAGE_CODES = {
    "invalid_image", "invalid_image_format", "invalid_base64_image", "invalid_image_url",
    "image_too_large", "image_too_small", "image_parse_error", "invalid_image_mode",
    "image_file_too_large", "unsupported_image_media_type", "empty_image_file",
    "image_content_policy_violation",
}
_FILE_CODES = {"invalid_file", "invalid_file_format", "unsupported_file_type", "file_too_large"}
_VALIDATION = {None, "invalid_request", "invalid_request_error", "invalid_value", "invalid_type", "unsupported_value"}
_PATH = re.compile(r"(?:messages|input)(?:\.(?:[a-z_][a-z_0-9]*|[0-9]+)|\[[0-9]+\])+")
_IMAGE_TYPES = {"image", "input_image", "image_url"}


def _at_path(request: dict, path: object, locations: dict) -> tuple[dict, tuple] | None:
    """Walk every segment, remembering a registered enclosing block. Equal copies do not count."""
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        return None
    node = request
    match = None
    for key in re.findall(r"[a-z_][a-z_0-9]*|[0-9]+", path):
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and len(key) <= len(str(len(node))) and int(key) < len(node):
            node = node[int(key)]
        else:
            return None
        if isinstance(node, dict) and id(node) in locations:
            match = node, locations[id(node)]
    return match


def classify_media_rejection(
    exc: Exception, request: dict, locations: dict[int, tuple[int, int, str | None]],
) -> MediaRejected | None:
    """Return a sanitized error only when a documented media code and its locator identify the attachment."""
    if not locations or not isinstance(exc, openai.APIStatusError):
        return None
    if exc.response.status_code not in (400, 422) or not isinstance(exc.body, dict):
        return None
    detail = exc.body
    message = detail.get("message")
    if not isinstance(message, str):
        return None
    path, code = detail.get("param"), detail.get("code")
    category = detail.get("type")
    if (category is not None and not isinstance(category, str)) or (code is not None and not isinstance(code, str)):
        return None
    if category in _IMAGE_CODES or category in _FILE_CODES:
        if code is not None and code != category:
            return None
        code = category
    elif category not in _VALIDATION:
        return None
    # Only the documented image and file codes identify media. A generic
    # validation error, even one whose text mentions an image, stays an
    # ordinary error; the user decides what to remove (task 11).
    if code not in _IMAGE_CODES and code not in _FILE_CODES:
        return None
    target = _at_path(request, path, locations)
    if target is None:
        return None
    part, (message_index, block_index, call_id) = target
    image = part["type"] in _IMAGE_TYPES
    if image != (code in _IMAGE_CODES):
        return None
    noun = "image" if image else "PDF"
    return MediaRejected(f"The provider rejected this {noun} attachment.",
                         message_index=message_index, block_index=block_index, call_id=call_id)


# Observed on 2026-12-02. The error's base64 label is the API's field
# description; the request names the actual base64 string source.data.
_MESSAGES_IMAGE_PATH = re.compile(
    r"(messages\.[0-9]+\.content\.[0-9]+(?:(?:\.tool_result)?\.content\.[0-9]+)?)"
    r"\.image\.source\.base64: "
)


def classify_messages_media_rejection(
    exc: anthropic.APIStatusError, request: dict, locations: dict[int, tuple[int, int, str | None]],
) -> MediaRejected | None:
    """Attribute a Messages validation diagnostic only to a registered base64 image."""
    if not locations or exc.status_code != 400 or not isinstance(exc.body, dict):
        return None
    detail = exc.body.get("error", exc.body)
    if not isinstance(detail, dict) or detail.get("type") != "invalid_request_error":
        return None
    message = detail.get("message")
    match = _MESSAGES_IMAGE_PATH.match(message) if isinstance(message, str) else None
    if match is None:
        return None
    wire_path = match[1].replace(".tool_result.content.", ".content.")
    target = _at_path(request, wire_path + ".source.data", locations)
    if target is None:
        return None
    part, (message_index, block_index, call_id) = target
    if part["type"] != "image" or part["source"]["type"] != "base64":
        return None
    return MediaRejected("The provider rejected this image attachment (HTTP 400).",
                         message_index=message_index, block_index=block_index, call_id=call_id)
